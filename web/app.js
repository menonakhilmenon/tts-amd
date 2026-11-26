/* app.js — Ignis browser front-end.
 *
 * Built against docs/web-protocol.md §1 (audio formats) and §3 (WS messages).
 * No frameworks, no build step, no network fetches beyond this origin: the
 * page has to work with the machine offline, because the whole stack is
 * local.
 *
 * Shape of the thing:
 *   - Two AudioContexts (16 kHz capture, 24 kHz playback) so the browser
 *     owns every sample-rate conversion. See docs/web-migration.md §5.3.
 *   - One WebSocket carrying binary PCM both ways plus JSON control frames.
 *   - The audio thread is the clock. Timers in a background tab get
 *     throttled to once a minute; audio callbacks do not. So the heartbeat,
 *     the mic-silence watchdog and the reconnect bookkeeping are all driven
 *     off capture-worklet messages, with a slow setInterval only as a
 *     backstop for the case where audio itself has stopped flowing
 *     (migration doc §5.10).
 */

(function () {
  'use strict';

  /* ------------------------------------------------------------------ *
   * Constants
   * ------------------------------------------------------------------ */

  const CAPTURE_RATE = 16000; // protocol §1
  const PLAYBACK_RATE = 24000; // protocol §1 — SNAC native
  const FRAME_SAMPLES = 512; // protocol §1 — segmenter CHUNK
  const FPS = CAPTURE_RATE / FRAME_SAMPLES; // 31.25 capture frames/sec

  // Heartbeat, counted in capture frames rather than milliseconds.
  const PING_EVERY = Math.round(12 * FPS); // ping every ~12 s
  const PONG_DEADLINE = Math.round(12 * FPS); // no pong in ~12 s -> half-open

  // Mic watchdogs. A wedged Blue mic streams exact 0.0 samples (see the
  // blue-mic-hardware-mute note); "quiet" is the softer suspicion.
  const DEAD_SILENCE_FRAMES = Math.round(3 * FPS); // 3 s of literal zeros
  const NEAR_SILENCE_FRAMES = Math.round(10 * FPS); // 10 s below -80 dBFS
  const NEAR_SILENCE_PEAK = 1e-4;

  const RECONNECT_BASE = 500;
  const RECONNECT_MAX = 15000;

  // Don't let the socket's send queue become a second, invisible audio
  // buffer. If the WS stalls, dropping mic frames is strictly better than
  // delivering a minute-old backlog to the segmenter.
  const MAX_BUFFERED = 128 * 1024;

  const MAX_LOG_LINES = 800;
  const MAX_SYS_LINES = 200;

  // A confirm button is armed only after this long on screen. The whole
  // point of button confirmation (migration doc §5.8) is that it cannot be
  // triggered by accident; an Enter or a click already in flight when the
  // card appears would defeat that.
  const CONFIRM_ARM_MS = 400;

  /* ------------------------------------------------------------------ *
   * DOM
   * ------------------------------------------------------------------ */

  const $ = (id) => document.getElementById(id);

  const el = {
    connect: $('connect'),
    disconnect: $('disconnect'),
    connDot: $('conn-dot'),
    connText: $('conn-text'),
    pillListening: $('pill-listening'),
    pillThinking: $('pill-thinking'),
    pillSpeaking: $('pill-speaking'),
    ptt: $('ptt'),
    openmic: $('openmic'),
    cancel: $('cancel'),
    meter: $('meter'),
    micNote: $('mic-note'),
    device: $('device'),
    deviceRow: $('device-row'),
    log: $('log'),
    sys: $('sys'),
    pending: $('pending'),
    compose: $('compose'),
    text: $('text'),
    session: $('session'),
    engine: $('engine'),
    buffer: $('buffer'),
    glitches: $('glitches'),
    autoscroll: $('autoscroll'),
    agents: $('agents'),
    agentsSummary: $('agents-summary'),
    agentsRefresh: $('agents-refresh'),
    agentsHint: $('agents-hint'),

    // The left column's two views (protocol §3.6). The transcript is what
    // was said; the map is what is running.
    tabLog: $('tab-log'),
    tabMap: $('tab-map'),
    followRow: $('follow-row'),
    map: $('map'),
    mapCanvas: $('map-canvas'),
    mapLegend: $('map-legend'),
    mapDetail: $('map-detail'),
    mapNote: $('map-note'),

    // The controls (protocol §3.4). Every one of these sends {"t":"op"}.
    targetForm: $('target-form'),
    targetName: $('target-name'),
    targetText: $('target-text'),
    targetElev: $('target-elev'),
    targetElevRow: $('target-elev-row'),
    targetClear: $('target-clear'),
    targetConfirm: $('target-confirm'),

    dispatchCard: $('dispatch-card'),
    dispatchForm: $('dispatch-form'),
    dispatchNote: $('dispatch-note'),
    dispatchConfirm: $('dispatch-confirm'),
    dAgent: $('d-agent'),
    dProject: $('d-project'),
    dInstruction: $('d-instruction'),
    dElevated: $('d-elevated'),

    remindersCard: $('reminders-card'),
    reminders: $('reminders'),
    remindersSummary: $('reminders-summary'),
    remindersRefresh: $('reminders-refresh'),
    remindForm: $('remind-form'),
    rMins: $('r-mins'),
    rText: $('r-text'),

    machineCard: $('machine-card'),
    voicemodeRow: $('voicemode-row'),
    vmOn: $('vm-on'),
    vmOff: $('vm-off'),
    projects: $('projects'),
    projectsRow: $('projects-row'),
    projectsRefresh: $('projects-refresh'),
  };

  /* ------------------------------------------------------------------ *
   * State
   * ------------------------------------------------------------------ */

  const S = {
    ws: null,
    conn: 'idle', // idle | connecting | live | retrying | closed
    wantConnected: false,
    attempt: 0,
    reconnectTimer: null,
    reconnectAt: 0,

    capCtx: null,
    playCtx: null,
    capNode: null,
    playNode: null,
    micStream: null,
    micSource: null,
    deviceId: null,

    mode: 'ptt', // ptt | openmic
    pttDown: false,
    transmitting: false,

    // Server-reported state (§3 "state").
    listening: false,
    thinking: false,
    speaking: false,

    // Audio-thread clock.
    framesSincePing: 0,
    framesSincePong: 0,
    awaitingPong: false,
    lastFrameAt: 0,

    silentFrames: 0,
    quietFrames: 0,
    micWarning: '',

    level: 0, // rms, linear
    peak: 0, // peak, linear
    peakHold: 0, // normalised 0..1, decays
    bufferMs: 0,
    underruns: 0,
    overflows: 0,

    replyEl: null,
    replyText: '',

    session: null,
    engine: null,

    // Last {"t":"agents"} payload. Kept so the age column can be re-rendered
    // on a local timer without asking the server for anything.
    agents: null,
    // Which folded session groups the user has opened, by kind|project|status
    // rather than by index: the board re-sorts itself as statuses change, and
    // an expansion that followed position would jump to a different group.
    // Shared by both views — expand a group on the board and the map shows
    // the same three nodes, because it is one question being asked twice.
    agentExpanded: {},
    // Projects the user has folded away, by project key. Absent = open: a
    // board that hides things by default is a board you stop trusting.
    projCollapsed: {},

    // ---- the left column's views (§3.6) --------------------------------
    view: 'log', // log | map
    // Which node the map is pointing at, by node key. Not the same thing as
    // S.target: a project or the root can be inspected and neither can be
    // addressed, and clicking an agent node does both.
    mapPick: null,

    // ---- the command layer (protocol §3.3, §3.4) ----------------------
    // What this page may invoke, from {"t":"ops"} on connect. The controls
    // are built from it: which ones exist at all, the agent picker's
    // choices, the reminder field's range. Not a copy of the schema kept
    // here — that is the drift the registry exists to delete.
    catalog: null,
    // Outstanding {"t":"op"} requests, by the `rid` they will be answered
    // on. A result has to say which request it answers: the page can have
    // several in flight (a board refresh, a read, a dispatch).
    opSeq: 0,
    opWait: {},
    // Armed confirmations, by SLOT — a string naming the control that asked,
    // e.g. "job|42|job.stop" or "dispatch". Several controls may legitimately
    // hold their own question at once; the server's store is keyed by the
    // token, which is derived from (op, args), so they cannot be confused.
    // Each entry keeps the exact args it armed with, because the second click
    // must re-send them byte for byte.
    confirm: {},
    // Which row the send box points at: {kind, id, label, job}. An EXACT
    // identity, never a sentence — this is what replaced the composer prefill
    // that docs/command-layer.md §1.1 exists to describe.
    target: null,
    projects: null,
    reminders: null,
    // Confirmations armed elsewhere and waiting for a click here (§3.5).
    // `pendingShown` is the id list currently on screen, so the age tick can
    // re-render without re-arming every card's safety delay.
    pendingCards: [],
    pendingShown: null,
  };

  /* ------------------------------------------------------------------ *
   * Small helpers
   * ------------------------------------------------------------------ */

  function clock() {
    const d = new Date();
    const p = (n) => String(n).padStart(2, '0');
    return p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
  }

  function trim(node, max) {
    while (node.childElementCount > max) node.removeChild(node.firstElementChild);
  }

  function nearBottom(node) {
    return node.scrollHeight - node.scrollTop - node.clientHeight < 80;
  }

  /* ------------------------------------------------------------------ *
   * Transcript + system log
   * ------------------------------------------------------------------ */

  // Transcript rows awaiting a verdict, id -> line element. Bounded, because
  // a verdict is not guaranteed to arrive: a controller killed mid-command
  // never sends one, and a Map that only ever grows is a leak in a page that
  // is meant to stay open for days. The log itself trims at MAX_LOG_LINES, so
  // an entry can also outlive the row it points at — harmless, since marking
  // a detached node changes nothing anyone can see.
  const HEARD_PENDING_MAX = 64;
  const heardRows = new Map();

  function rememberHeard(id, line) {
    heardRows.set(id, line);
    while (heardRows.size > HEARD_PENDING_MAX) {
      heardRows.delete(heardRows.keys().next().value);
    }
  }

  /* Mark a transcript with what the controller decided about it.
     `answered` is the ordinary case and deliberately leaves no mark: a page
     that decorates every line teaches the eye to ignore decorations. Only
     silence gets a tag, because silence is the thing that used to be
     indistinguishable from a hang. */
  function markHeard(id, verdict, detail) {
    const line = heardRows.get(id);
    if (!line) return;
    heardRows.delete(id);
    if (verdict === 'answered') return;
    line.classList.add('ignored');
    const tag = document.createElement('span');
    tag.className = 'verdict';
    tag.textContent = verdict === 'noise' ? 'ignored — noise' : 'ignored — ' + verdict;
    if (detail) tag.title = detail;
    line.appendChild(tag);
  }

  function appendLine(cls, who, text, extra) {
    // Preserve scrollback: only follow the tail if the user is already at
    // the tail (or has explicitly asked to follow).
    const follow = el.autoscroll.checked || nearBottom(el.log);

    const line = document.createElement('div');
    line.className = 'line ' + cls;

    const t = document.createElement('span');
    t.className = 'ts';
    t.textContent = clock();
    line.appendChild(t);

    const w = document.createElement('span');
    w.className = 'who';
    w.textContent = who;
    line.appendChild(w);

    const b = document.createElement('span');
    b.className = 'body';
    b.textContent = text;
    line.appendChild(b);

    if (extra) line.appendChild(extra);

    el.log.appendChild(line);
    trim(el.log, MAX_LOG_LINES);
    if (follow) el.log.scrollTop = el.log.scrollHeight;
    return b;
  }

  /* Confidence badge.
   * The server's `conf` is whisper's avg_logprob: more negative is worse.
   * The operator's calibration (from the migration brief): about -0.3 is a
   * clean read, about -0.9 is noise. Map that band onto a hue so a mishear
   * is diagnosable at a glance without having to read the number. */
  function confBadge(conf) {
    const span = document.createElement('span');
    span.className = 'conf';
    const q = Math.max(0, Math.min(1, (conf + 0.9) / 0.6));
    span.style.setProperty('--q', String(q));
    span.textContent = conf.toFixed(2);
    span.title =
      'STT confidence (avg logprob): ' +
      conf.toFixed(3) +
      ' — around -0.3 is clean, around -0.9 is noise.';
    return span;
  }

  function sys(level, msg) {
    const follow = nearBottom(el.sys);
    const line = document.createElement('div');
    line.className = 'sysline ' + (level || 'info');
    line.textContent = clock() + '  ' + msg;
    el.sys.appendChild(line);
    trim(el.sys, MAX_SYS_LINES);
    if (follow) el.sys.scrollTop = el.sys.scrollHeight;
  }

  /* ------------------------------------------------------------------ *
   * Connection / state indication
   * ------------------------------------------------------------------ */

  function setConn(kind, text) {
    S.conn = kind;
    el.connDot.className = 'dot ' + kind;
    el.connText.textContent = text;
    document.body.dataset.conn = kind;
    // The agent panel's "stale" marker is a function of this.
    renderAgents();
  }

  function renderPills() {
    el.pillListening.classList.toggle('on', !!S.listening);
    el.pillThinking.classList.toggle('on', !!S.thinking);
    el.pillSpeaking.classList.toggle('on', !!S.speaking);
    el.session.textContent = S.session || '—';
    el.engine.textContent = S.engine || '—';
  }

  function renderMode() {
    el.openmic.checked = S.mode === 'openmic';
    el.ptt.disabled = S.mode === 'openmic';
    el.ptt.classList.toggle('held', S.transmitting && S.mode === 'ptt');
    document.body.dataset.mode = S.mode;
    el.ptt.textContent =
      S.mode === 'openmic'
        ? 'Open mic — always transmitting'
        : S.transmitting
          ? 'Listening… (release to send)'
          : 'Hold to talk  (or hold Space)';
  }

  /* ------------------------------------------------------------------ *
   * Input level meter
   * ------------------------------------------------------------------ */

  const SEGMENTS = 48;

  function normLevel(v) {
    if (!(v > 0)) return 0;
    const db = 20 * Math.log10(v);
    return Math.max(0, Math.min(1, (db + 60) / 60)); // -60 dBFS .. 0 dBFS
  }

  function drawMeter() {
    const c = el.meter;
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(1, Math.round(c.clientWidth * dpr));
    const h = Math.max(1, Math.round(c.clientHeight * dpr));
    if (c.width !== w || c.height !== h) {
      c.width = w;
      c.height = h;
    }
    const g = c.getContext('2d');
    g.clearRect(0, 0, w, h);

    const lvl = normLevel(S.level);
    const pk = normLevel(S.peak);
    if (pk > S.peakHold) S.peakHold = pk;
    else S.peakHold = Math.max(0, S.peakHold - 0.008); // ~0.5 s fall

    const gap = Math.max(1, Math.round(1 * dpr));
    const segW = (w - gap * (SEGMENTS - 1)) / SEGMENTS;
    const lit = Math.round(lvl * SEGMENTS);
    const holdIdx = Math.round(S.peakHold * SEGMENTS) - 1;

    for (let i = 0; i < SEGMENTS; i++) {
      const frac = i / SEGMENTS;
      const on = i < lit;
      const isHold = i === holdIdx && holdIdx >= 0;
      let color;
      if (frac > 0.9) color = on || isHold ? '#ff5a5a' : '#3a1d20';
      else if (frac > 0.75) color = on || isHold ? '#f2c14e' : '#3a3320';
      else color = on || isHold ? '#3ddc84' : '#1e2a23';
      g.fillStyle = color;
      g.fillRect(Math.round(i * (segW + gap)), 0, Math.ceil(segW), h);
    }
  }

  function frameLoop() {
    if (S.capCtx) drawMeter();

    if (S.conn === 'retrying' && S.reconnectAt) {
      const left = Math.max(0, Math.ceil((S.reconnectAt - Date.now()) / 1000));
      el.connText.textContent =
        'Reconnecting in ' + left + 's  (attempt ' + S.attempt + ')';
    }
    requestAnimationFrame(frameLoop);
  }
  requestAnimationFrame(frameLoop);

  function setMicNote(text, kind) {
    if (S.micWarning === text) return;
    S.micWarning = text;
    el.micNote.textContent = text;
    el.micNote.className = 'mic-note ' + (kind || '');
    if (text && kind === 'error') sys('error', text);
  }

  /* ------------------------------------------------------------------ *
   * WebSocket
   * ------------------------------------------------------------------ */

  function wsURL() {
    // The server injects the real token into the served HTML. If we are
    // looking at the un-substituted placeholder we are almost certainly
    // being served by something other than ignis-web.py; say so rather than
    // silently failing the handshake.
    let token = window.IGNIS_TOKEN;
    if (!token || token === '__IGNIS_TOKEN__') {
      token = '';
      sys('warn', 'No session token in the page — the server will likely refuse the handshake.');
    }
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    return proto + '//' + location.host + '/ws?token=' + encodeURIComponent(token);
  }

  function sendJSON(obj) {
    if (!S.ws || S.ws.readyState !== WebSocket.OPEN) return false;
    S.ws.send(JSON.stringify(obj));
    return true;
  }

  function openSocket() {
    if (S.reconnectTimer) {
      clearTimeout(S.reconnectTimer);
      S.reconnectTimer = null;
    }
    setConn('connecting', 'Connecting…');

    let ws;
    try {
      ws = new WebSocket(wsURL());
    } catch (e) {
      sys('error', 'WebSocket construction failed: ' + e.message);
      scheduleReconnect();
      return;
    }
    ws.binaryType = 'arraybuffer';
    S.ws = ws;

    ws.onopen = () => {
      S.attempt = 0;
      S.reconnectAt = 0;
      S.awaitingPong = false;
      S.framesSincePing = 0;
      S.framesSincePong = 0;
      setConn('live', 'Connected');
      sendJSON({ t: 'hello', mode: S.mode });
      // The capability list, once per connection: it is what the controls
      // below are built from, and the server generates it from the registry
      // rather than this page keeping a copy (protocol §3.3, §3.4).
      sendJSON({ t: 'ops' });
    };

    ws.onmessage = (ev) => {
      if (typeof ev.data === 'string') {
        let m;
        try {
          m = JSON.parse(ev.data);
        } catch (e) {
          sys('warn', 'Unparseable text frame from server.');
          return;
        }
        handleMessage(m);
        return;
      }
      // Binary => TTS PCM s16le @24k (protocol §1).
      if (ev.data instanceof ArrayBuffer) handleAudio(ev.data);
    };

    ws.onerror = () => {
      // onerror is always followed by onclose; the close handler does the
      // work. Logging here only helps distinguish "refused" from "dropped".
      if (S.conn === 'connecting') sys('warn', 'Connection attempt failed.');
    };

    ws.onclose = (e) => {
      S.ws = null;
      S.session = null;
      // Nothing will answer these now. Tell each control so, rather than
      // leaving it waiting out its timeout for a socket that is already gone.
      const waiting = S.opWait;
      S.opWait = {};
      Object.keys(waiting).forEach((rid) => {
        waiting[rid].done(localFailure(waiting[rid].op, 'offline',
                                       'the socket closed'));
      });
      renderPills();
      // Playback state belongs to the session that just died; keep queued
      // audio out of the next one.
      flushPlayback();
      if (!S.wantConnected) {
        setConn('closed', 'Disconnected');
        return;
      }
      sys(
        'warn',
        'Socket closed (' + e.code + (e.reason ? ' ' + e.reason : '') + ').'
      );
      scheduleReconnect();
    };
  }

  function scheduleReconnect() {
    if (!S.wantConnected) return;
    S.attempt += 1;
    // Exponential backoff with jitter, so a server restart doesn't get a
    // thundering herd from several tabs at once.
    const delay =
      Math.min(RECONNECT_MAX, RECONNECT_BASE * Math.pow(1.7, S.attempt - 1)) +
      Math.random() * 400;
    S.reconnectAt = Date.now() + delay;
    setConn('retrying', 'Reconnecting…');
    S.reconnectTimer = setTimeout(openSocket, delay);
  }

  function closeSocket(code, reason) {
    if (S.reconnectTimer) {
      clearTimeout(S.reconnectTimer);
      S.reconnectTimer = null;
    }
    if (S.ws) {
      try {
        S.ws.close(code || 1000, reason || 'client');
      } catch (e) {
        /* already closing */
      }
      S.ws = null;
    }
  }

  /* ------------------------------------------------------------------ *
   * Server -> client messages (protocol §3)
   * ------------------------------------------------------------------ */

  function handleMessage(m) {
    switch (m.t) {
      case 'hello':
        S.session = m.session || null;
        S.engine = m.engine || null;
        if (m.mode && m.mode !== S.mode) {
          // The server is the authority on mode (it may downgrade a second
          // tab, or refuse open-mic). Follow it rather than fight it.
          S.mode = m.mode;
          renderMode();
        }
        renderPills();
        sys('info', 'Session ' + (m.session || '?') + ' — engine ' + (m.engine || '?'));
        break;

      case 'state':
        if (typeof m.listening === 'boolean') S.listening = m.listening;
        if (typeof m.thinking === 'boolean') S.thinking = m.thinking;
        if (typeof m.speaking === 'boolean') S.speaking = m.speaking;
        if (m.mode && m.mode !== S.mode) {
          S.mode = m.mode;
          renderMode();
        }
        renderPills();
        break;

      case 'transcript': {
        const badge =
          m.source === 'stt' && typeof m.conf === 'number' ? confBadge(m.conf) : null;
        const body = appendLine(
          'heard' + (m.source === 'typed' ? ' typed' : ''),
          m.source === 'typed' ? 'typed' : 'heard',
          m.text || '',
          badge
        );
        // Remember the row so its verdict can find it. appendLine returns the
        // body span; the class and the tag go on the line that holds it.
        if (m.id && body && body.parentNode) rememberHeard(m.id, body.parentNode);
        // A new utterance ends the previous streamed reply, whatever the
        // server said about `final`.
        S.replyEl = null;
        S.replyText = '';
        break;
      }

      case 'verdict':
        markHeard(m.id, m.verdict || 'silent', m.detail || '');
        break;

      case 'reply': {
        const text = m.text || '';
        if (!S.replyEl) {
          S.replyEl = appendLine('said', 'ignis', text, null);
          S.replyText = text;
        } else {
          // The contract does not say whether streamed `text` is cumulative
          // or a delta, so detect it: if the new text extends what we have,
          // it is cumulative and replaces; otherwise it is a delta and
          // appends. Both spellings render correctly.
          if (text.startsWith(S.replyText)) S.replyText = text;
          else S.replyText += text;
          S.replyEl.textContent = S.replyText;
          if (el.autoscroll.checked) el.log.scrollTop = el.log.scrollHeight;
        }
        if (m.final) {
          S.replyEl = null;
          S.replyText = '';
        }
        break;
      }

      case 'flush':
        flushPlayback();
        break;

      case 'audio_end':
        // Not "stopped speaking" — the ring may still hold up to ~150 ms.
        // The worklet tells us when it has actually drained.
        if (S.playNode) S.playNode.port.postMessage({ type: 'end' });
        break;

      case 'pending':
        // The whole SET, change-gated by the server (§3.5).
        S.pendingCards = m.cards || [];
        renderPending();
        break;

      case 'agents':
        S.agents = m;
        renderAgents();
        break;

      case 'ops':
        // The generated capability list (§3.3). Every control on this page is
        // built from it — which ones exist at all, the dispatch picker's
        // choices, the reminder field's range. Nothing here restates a schema.
        S.catalog = m.catalog || {};
        sys('info', Object.keys(S.catalog).length
                    + ' ops available to this page.');
        applyCatalog();
        refreshProjects();
        refreshReminders();
        break;

      case 'op-result': {
        // EVERY refusal arrives this way, never as {"t":"error"} — a page
        // that has to parse two shapes to learn what happened will end up
        // parsing only one of them.
        const w = S.opWait[m.rid];
        delete S.opWait[m.rid];
        if (!w) {
          sys('warn', 'A result arrived for a request this page did not make'
                      + ' (rid ' + JSON.stringify(m.rid) + '): '
                      + (m.op || '?') + ' '
                      + (m.ok ? 'ok' : 'refused (' + ((m.error || {}).code
                                                      || '?') + ')'));
          break;
        }
        w.done(m);
        break;
      }

      case 'log':
        sys(m.level || 'info', m.msg || '');
        break;

      case 'error':
        sys('error', m.msg || 'unknown error');
        appendLine('err', 'error', m.msg || 'unknown error', null);
        break;

      case 'pong':
        S.awaitingPong = false;
        S.framesSincePong = 0;
        break;

      default:
        sys('warn', 'Unknown message type: ' + JSON.stringify(m.t));
        break;
    }
  }

  function handleAudio(buf) {
    if (!S.playNode) return;
    if (buf.byteLength < 2) return;
    // s16le => Int16Array needs an even byte length and 2-byte alignment.
    // ArrayBuffers from a WS frame always start at offset 0, so alignment is
    // free; an odd length would mean a truncated frame, so drop the orphan
    // byte rather than throwing.
    const usable = buf.byteLength & ~1;
    const pcm = new Int16Array(buf, 0, usable / 2);
    S.playNode.port.postMessage({ type: 'pcm', pcm }, [pcm.buffer]);
  }

  function flushPlayback() {
    if (S.playNode) S.playNode.port.postMessage({ type: 'flush' });
    S.bufferMs = 0;
  }

  /* ------------------------------------------------------------------ *
   * Pending confirmations (protocol §3 "pending" and §3.5)
   *
   * Confirmations armed SOMEWHERE ELSE — by voice, or from a terminal. A
   * control on this page asks its own question where it stands (§3.4); these
   * have no control to ask from, because the thing that armed them was a
   * sentence spoken at the room.
   *
   * The server sends the whole SET, so a card appears and disappears with the
   * record rather than needing a second message meaning "that one is gone".
   * Redeeming is re-sending the armed op with its token, exactly as a row
   * does; the id, the op and its arguments all ride in the card, because the
   * token is derived from them and nothing but a byte-identical re-send can
   * redeem it.
   * ------------------------------------------------------------------ */

  const PENDING_HEAD = {
    elevation: 'Confirm elevated permissions',
    undo: 'Confirm undo',
  };

  function renderPending() {
    const now = Date.now();
    const cards = (S.pendingCards || []).filter(
      (c) => c.id && (!c.expires || c.expires * 1000 > now));

    // Nothing to redraw, and redrawing anyway would re-arm every card's
    // safety delay on a 15 s timer.
    const ids = cards.map((c) => c.id).join(',');
    if (ids === S.pendingShown) return;
    S.pendingShown = ids;

    // If a button currently has focus, a keystroke already on its way would
    // land on whatever button occupies that spot next. Drop focus so an
    // arriving card cannot inherit it.
    if (document.activeElement && document.activeElement.tagName === 'BUTTON') {
      document.activeElement.blur();
    }

    el.pending.textContent = '';
    cards.forEach((c) => el.pending.appendChild(pendingCard(c)));
  }

  function pendingCard(c) {
    const card = document.createElement('div');
    card.className = 'pending-card ' + (c.kind || '');

    const head = document.createElement('div');
    head.className = 'pending-head';
    head.textContent = PENDING_HEAD[c.kind] || 'Confirmation required';
    card.appendChild(head);

    const body = document.createElement('div');
    body.className = 'pending-body';
    // The same phrasing a row uses, over the same structured summary — one
    // place where the op layer's facts become a sentence.
    body.textContent = confirmQuestion({ op: c.op, summary: c.summary,
                                         label: '' });
    card.appendChild(body);

    const row = document.createElement('div');
    row.className = 'pending-row';

    const yes = document.createElement('button');
    yes.type = 'button';
    yes.className = 'btn danger';
    yes.disabled = true; // armed after CONFIRM_ARM_MS, see below
    yes.textContent = 'Confirm';

    const no = document.createElement('button');
    no.type = 'button';
    no.className = 'btn ghost';
    no.textContent = 'Dismiss';

    row.appendChild(yes);
    row.appendChild(no);
    card.appendChild(row);

    const note = document.createElement('div');
    note.className = 'pending-note';
    note.textContent = 'Arming…';
    card.appendChild(note);

    setTimeout(() => {
      yes.disabled = false;
      note.textContent =
        'Click Confirm — this is deliberately not keyboard-focused.';
    }, CONFIRM_ARM_MS);

    yes.addEventListener('click', () => {
      // RE-SEND THE ARMED OP WITH ITS TOKEN. Not `confirm.redeem`, which
      // exists for a caller holding only an id: that route never reaches an
      // op body with the record's captured state, so an elevation redeemed
      // through it would quietly run with `edits` and an undo would delete
      // nothing (docs/command-protocol.md §5.4, §2.11).
      runOp('pending|' + c.id, c.op, c.args || {}, {
        confirm: c.id,
        done: (env) => {
          if (env.ok) {
            appendLine('sys', 'confirmed', head.textContent + ' — '
                                           + body.textContent, null);
          } else {
            sys('warn', 'That confirmation did not go through ('
                        + ((env.error || {}).code || '?') + ').');
          }
        },
      });
      card.remove();
      S.pendingShown = null; // let the next set rebuild from scratch
    });

    // The protocol has no "reject" message; dismissing just clears the card
    // locally and lets the record's own window expire.
    no.addEventListener('click', () => {
      sys('info', 'Dismissed — the confirmation lapses on its own.');
      card.remove();
      S.pendingShown = null;
    });
    return card;
  }

  /* ------------------------------------------------------------------ *
   * The command layer (protocol §3.3, §3.4)
   *
   * This is the point of the whole refactor. Clicking a job row used to
   * compose the English sentence `tell Locke to ` and ship it back as
   * {"t":"text"}, so the server could recover an integer the page already
   * had — through two model calls and a fuzzy resolver that guesses when it
   * is unsure. A click carries an exact identity; an op is how it stays one.
   *
   * Three rules below are load-bearing:
   *
   * 1. REDEEMING IS RE-SENDING THE OP WITH ITS TOKEN, never `confirm.redeem`.
   *    Only the re-execute branch hands an op body the confirm record's
   *    captured state, and that is the only thing that can grant
   *    perm:"full" (docs/command-protocol.md §5.4). A "simplified" elevation
   *    button on confirm.redeem silently downgrades every grant.
   * 2. A CLICK HANDLER CLOSES OVER ITS OWN ROW'S DATA. The board redraws
   *    every few seconds; an action that looked its target back up in the
   *    current snapshot could be retargeted between the render and the click.
   * 3. THE CONTROLS COME FROM THE CATALOGUE. `{"t":"ops"}` says which ops
   *    exist, what their arguments are and which are gated; nothing here
   *    restates a schema.
   * ------------------------------------------------------------------ */

  // A request with no answer is a control stuck saying "working…" for ever.
  // Generous, because a mutating op queues behind `cmd_lock` and a command
  // that is still with the model can hold it for seconds.
  const OP_TIMEOUT_MS = 60000;

  // The four refusals that mean "the confirmation gate stopped this", as
  // opposed to "the op ran and said no" (ignis-web.py's GATE_CODES).
  const GATE_CODES = ['needs_confirm', 'mismatch', 'expired', 'nothing_pending'];

  function opSpec(name) {
    return (S.catalog && S.catalog[name]) || null;
  }

  /* A control whose op is not in the catalogue is not drawn at all. That is
   * the honest reading of a generated capability list: if the server will
   * not let this page invoke it, there is nothing to press. */
  function haveOp(name) {
    return !!opSpec(name);
  }

  function catArg(name, key) {
    const s = opSpec(name);
    return (s && s.args && s.args[key]) || null;
  }

  function catConfirmWhen(name) {
    const s = opSpec(name);
    return (s && s.confirm_when) || '';
  }

  /* One argument, shaped by the catalogue's declaration of it. The clamp is
   * the server's rule (reminder.create's `seconds` carries `clamp: true`),
   * applied here too so the page never shows a number it did not send. */
  function coerceArg(spec, raw) {
    if (!spec) return raw;
    if (spec.type === 'integer') {
      let n = Math.round(Number(raw));
      if (!isFinite(n)) return raw; // let the server answer bad_args
      if (spec.clamp) {
        if (typeof spec.minimum === 'number') n = Math.max(spec.minimum, n);
        if (typeof spec.maximum === 'number') n = Math.min(spec.maximum, n);
      }
      return n;
    }
    if (spec.type === 'boolean') return !!raw;
    if (spec.type === 'array') return Array.isArray(raw) ? raw : [raw];
    return raw;
  }

  function buildArgs(name, values) {
    const spec = opSpec(name);
    const args = spec ? spec.args || {} : {};
    const out = {};
    Object.keys(values).forEach((k) => {
      const v = values[k];
      // An absent optional argument is absent, not empty: `project_dir: ""`
      // is a path that does not exist, while omitting it is the distinct and
      // recoverable `project_required` (docs/command-protocol.md §5.2).
      if (v === undefined || v === null || v === '') return;
      out[k] = coerceArg(args[k], v);
    });
    return out;
  }

  /* ---- the wire ----------------------------------------------------- */

  /* An envelope this page made up because the request never reached the
   * server. `local` is what tells the outcome renderer apart from a real
   * refusal: the server's error codes are a closed vocabulary and neither of
   * these is in it, and nothing broadcast a log line for something that was
   * never sent. */
  function localFailure(name, code, message) {
    return { ok: false, local: true, op: name,
             error: { code: code, message: message } };
  }

  function sendOp(name, args, confirm, done) {
    S.opSeq += 1;
    const rid = 'c' + S.opSeq;
    const msg = { t: 'op', rid: rid, op: name, args: args || {} };
    if (confirm) msg.confirm = confirm;
    if (!sendJSON(msg)) {
      done(localFailure(name, 'offline', 'not connected'));
      return null;
    }
    S.opWait[rid] = { op: name, done: done, at: Date.now() };
    return rid;
  }

  /* What the page says about a result nobody else will.
   *
   * The server already broadcasts a {"t":"log"} line for every MUTATING op
   * that actually ran or was refused by its own body, to every open tab. Two
   * lines for one click is noise, so this stays quiet for exactly those and
   * speaks for the rest: read-only ops, and the confirmation gate — which
   * broadcasts nothing, because nothing happened. `mutates` comes from the
   * catalogue, so this cannot drift from what the server does. */
  function reportOp(env) {
    if (env.ok) return;
    const err = env.error || {};
    const code = err.code || '?';
    if (env.local) {
      sys('warn', env.op + ': ' + (err.message || code) + '.');
      return;
    }
    const spec = opSpec(env.op);
    if (spec && spec.mutates && GATE_CODES.indexOf(code) < 0) return;
    sys('warn', env.op + ' refused (' + code + ').');
  }

  /* One control, one op.
   *
   * `slot` names where the question goes if the server gates this. `opts`
   * carries `label` (display only — it never reaches an argument list),
   * `done` (what to do with the envelope) and, on a redeem, `confirm`. */
  function runOp(slot, name, args, opts) {
    opts = opts || {};
    sendOp(name, args, opts.confirm || null, (env) => {
      if (!env.ok && env.error && env.error.code === 'needs_confirm'
          && env.confirm) {
        // Nothing has happened. The server armed a token bound to this op and
        // these arguments, and the control asks its question in place.
        armConfirm(slot, name, args, env.confirm, opts);
        return;
      }
      clearConfirm(slot);
      renderConfirms();
      if (opts.done) opts.done(env);
      else reportOp(env);
    });
  }

  function armConfirm(slot, name, args, block, opts) {
    clearConfirm(slot);
    const ttl = Math.max(1, Number(block.ttl) || 20);
    // `confirm` must not survive into the next arming: a re-armed question
    // carrying the previous token would redeem nothing and report a mismatch.
    const keep = {};
    Object.keys(opts || {}).forEach((k) => {
      if (k !== 'confirm') keep[k] = opts[k];
    });
    const c = {
      id: block.id, op: name, args: args, summary: block.summary || {},
      label: keep.label || '', opts: keep,
    };
    // The token expires server-side; drop our copy on the same clock so a
    // dead question is not left on screen looking live.
    c.timer = setTimeout(() => {
      if (S.confirm[slot] === c) {
        delete S.confirm[slot];
        renderConfirms();
      }
    }, ttl * 1000);
    S.confirm[slot] = c;
    renderConfirms();
  }

  function clearConfirm(slot) {
    const c = S.confirm[slot];
    if (!c) return;
    if (c.timer) clearTimeout(c.timer);
    delete S.confirm[slot];
  }

  /* The question, composed here from the STRUCTURED summary the op layer
   * armed with. The server sends facts (`{"job_id":3,"total":7,…}`) and this
   * is the only place they become a sentence — which is why the same record
   * can be phrased in English here and in Ignis's voice on the speech path. */
  function confirmQuestion(c) {
    const s = c.summary || {};
    const who = c.label || s.name
      || (s.job_id !== undefined ? 'task ' + s.job_id : c.op);
    switch (c.op) {
      case 'job.stop':
        return 'Stop ' + who + '?';
      case 'job.undo':
        return 'Throw away ' + (s.total || 0) + ' file'
          + ((s.total === 1) ? '' : 's') + ' from ' + who
          + '? Nothing is committed, so this cannot be got back.';
      case 'job.dispatch':
        return 'Start ' + who + ' on ' + (s.project || 'that project')
          + ' with FULL permissions — commands, not just edits?';
      case 'job.send':
        return 'Continue ' + who + ' with FULL permissions?';
      case 'session.private':
        return s.on ? 'Make ' + who + ' private?'
          : 'Let Ignis read, quote and address ' + who + ' again?';
      case 'session.dismiss':
        return 'Take ' + who + ' off the board? (kept in retired/, not deleted)';
      default:
        return c.op + '?';
    }
  }

  function confirmBar(slot, c) {
    const bar = document.createElement('div');
    bar.className = 'agent-confirm';

    const q = document.createElement('span');
    q.className = 'q';
    q.textContent = confirmQuestion(c);
    const when = catConfirmWhen(c.op);
    if (when) q.title = c.op + ' — asks ' + when;
    bar.appendChild(q);

    const yes = document.createElement('button');
    yes.type = 'button';
    yes.className = 'rowact is-confirm';
    yes.textContent = 'confirm';
    yes.addEventListener('click', () => {
      // RE-SEND THE OP with its token — the same op, the same arguments, plus
      // `confirm`. Not confirm.redeem: that route never reaches an op body
      // with the record's captured state, so an elevation redeemed through it
      // would quietly run with `edits` (docs/command-protocol.md §5.4).
      const opts = {};
      Object.keys(c.opts).forEach((k) => { opts[k] = c.opts[k]; });
      opts.confirm = c.id;
      runOp(slot, c.op, c.args, opts);
    });
    bar.appendChild(yes);

    const no = document.createElement('button');
    no.type = 'button';
    no.className = 'rowact';
    no.textContent = 'cancel';
    no.addEventListener('click', () => {
      // Purely local: an unredeemed token expires on its own, and there is
      // nothing to undo because nothing was done.
      clearConfirm(slot);
      renderConfirms();
    });
    bar.appendChild(no);
    return bar;
  }

  /* Slots that live outside the agent board draw themselves here; the ones
   * that belong to a row are drawn by renderAgents. */
  function renderSlot(slot, box) {
    if (!box) return;
    box.textContent = '';
    const c = S.confirm[slot];
    if (c) box.appendChild(confirmBar(slot, c));
  }

  function renderConfirms() {
    renderAgents();
    renderSlot('dispatch', el.dispatchConfirm);
    renderSlot('send', el.targetConfirm);
  }

  // A control must not sit waiting for an answer that is never coming.
  setInterval(() => {
    const now = Date.now();
    Object.keys(S.opWait).forEach((rid) => {
      const w = S.opWait[rid];
      if (now - w.at < OP_TIMEOUT_MS) return;
      delete S.opWait[rid];
      w.done(localFailure(w.op, 'timeout', 'no answer from the server'));
    });
  }, 5000);

  /* ------------------------------------------------------------------ *
   * Agent overview (protocol §3 "agents")
   *
   * The same registry and job records the controller reads aloud for a
   * status report, rendered as a board you can glance at. The server pushes
   * a snapshot only when it changes; ages are ours to keep current, which is
   * why the payload carries epoch timestamps and not rendered strings.
   * ------------------------------------------------------------------ */

  const AGE_TICK_MS = 15000;

  const STATUS_WORD = {
    needs_input: 'needs input',
    running: 'running',
    starting: 'starting',
    pending: 'awaiting confirmation',
    idle: 'idle',
    done: 'finished',
    failed: 'failed',
    stopped: 'stopped',
  };

  function ago(epoch) {
    if (!epoch) return '';
    const s = Math.max(0, Date.now() / 1000 - epoch);
    if (s < 60) return Math.round(s) + 's';
    if (s < 3600) return Math.round(s / 60) + 'm';
    if (s < 86400) return Math.round(s / 3600) + 'h';
    return Math.round(s / 86400) + 'd';
  }

  function jobTitle(j) {
    return j.name || 'task ' + j.id;
  }

  /* Selecting a row points the send box at it — by its EXACT identity, which
   * is the whole difference from what this used to do. Until Phase 3b a row
   * click pre-filled the composer with `tell Locke to `, and the server then
   * spent two model calls and a fuzzy resolver recovering the integer 42 that
   * the page had held all along. */
  function selectTarget(t) {
    S.target = t;
    // A selection is about a different row now; a question armed for the old
    // one has nothing to do with this box any more.
    clearConfirm('send');
    renderTarget();
    renderAgents();
    el.targetText.focus();
  }

  function clearTarget() {
    S.target = null;
    clearConfirm('send');
    renderTarget();
    renderAgents();
  }

  function targetKey() {
    return S.target ? S.target.kind + '|' + S.target.id : '';
  }

  function renderTarget() {
    const t = S.target;
    el.targetForm.hidden = !t;
    el.agentsHint.hidden = !!t;
    if (t) {
      el.targetName.textContent = t.label + (t.job ? '' : ' · ' + t.kind);
      // `session.send` has no `elevated` argument, and the catalogue is what
      // says so — not a rule written down twice.
      el.targetElevRow.hidden = !(t.job && catArg('job.send', 'elevated'));
    }
    renderSlot('send', el.targetConfirm);
  }

  /* What a read puts in the transcript. `job.read` and `session.read` return
   * the message as data; the page renders it and the voice path speaks it —
   * neither is the op's business (docs/command-protocol.md §1.3). */
  function showRead(label, env) {
    if (env.ok) {
      appendLine('said', label, env.data.message || '(nothing recorded)', null);
      return;
    }
    const code = env.error && env.error.code;
    if (code === 'nothing_to_do') {
      sys('info', label + ' has not reported anything yet.');
      return;
    }
    if (code === 'private_session') {
      sys('info', label + ' is private — nothing was recorded to read.');
      return;
    }
    reportOp(env);
  }

  function showDiff(label, env) {
    if (!env.ok) {
      reportOp(env);
      return;
    }
    const d = env.data;
    const changed = d.files || [];
    const fresh = d['new'] || [];
    const n = changed.length + fresh.length;
    const bits = [n + ' file' + (n === 1 ? '' : 's'),
                  '+' + (d.added || 0) + ' / -' + (d.removed || 0)];
    if ((d.commits || []).length) {
      bits.push((d.commits || []).length + ' commit'
                + (d.commits.length === 1 ? '' : 's'));
    }
    const names = changed.concat(fresh.map((f) => f + '  (new)'));
    appendLine('sys', 'diff',
               label + ' — ' + bits.join(' · ')
               + (names.length ? '\n' + names.join('\n') : ''), null);
  }

  /* One row-action descriptor, or null when the catalogue does not offer the
   * op. `.filter(Boolean)` at the call site is what drops it. */
  function rowact(opName, text, title, danger, slot, run) {
    if (opName && !haveOp(opName)) return null;
    return { text: text, title: title, danger: !!danger, slot: slot, run: run };
  }

  function agentRow(o) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'agent';
    b.dataset.status = o.status;
    if (o.title) b.title = o.title;

    const dot = document.createElement('span');
    dot.className = 'agent-dot';
    b.appendChild(dot);

    const main = document.createElement('div');
    main.className = 'agent-main';

    const title = document.createElement('div');
    title.className = 'agent-title';
    const name = document.createElement('span');
    name.className = 'agent-name';
    name.textContent = o.name;
    title.appendChild(name);
    (o.flags || []).forEach((f) => {
      const span = document.createElement('span');
      span.className = 'agent-flag' + (f.accent ? ' agent-focus' : '');
      span.textContent = '  ' + f.text;
      title.appendChild(span);
    });
    main.appendChild(title);

    const meta = document.createElement('div');
    meta.className = 'agent-meta';
    meta.textContent = o.meta;
    main.appendChild(meta);

    if (o.sub) {
      const sub = document.createElement('div');
      sub.className = 'agent-sub';
      sub.textContent = o.sub;
      main.appendChild(sub);
    }
    b.appendChild(main);

    const age = document.createElement('span');
    age.className = 'agent-age';
    age.textContent = ago(o.since);
    b.appendChild(age);

    // A row with no `onSelect` is one nothing may be addressed to: a folded
    // summary, which stands for several sessions and can name none of them,
    // or a private one, which Ignis has been told to leave alone.
    if (o.onSelect) {
      b.addEventListener('click', o.onSelect);
      if (o.selected) b.classList.add('agent-selected');
    } else {
      b.classList.add('agent-inert');
      // Still a row, still readable, still carries its tooltip — but out of
      // the tab order and announced as unavailable, because there is nothing
      // behind it to activate. `disabled` would suppress the tooltip in some
      // engines, which is the one thing the row still has to say.
      b.setAttribute('aria-disabled', 'true');
      b.tabIndex = -1;
    }

    const acts = actionsEl(o.actions);

    // No actions: the row is the whole thing, as it was before row actions
    // existed. Returning the bare button keeps that case byte-identical.
    if (!acts) return b;

    const wrap = document.createElement('div');
    wrap.className = 'agent-wrap';
    wrap.appendChild(b);
    wrap.appendChild(acts);
    return wrap;
  }

  /* The action strip for one thing — or, while one of its actions is holding
   * an armed question, that question instead: as long as a row is asking,
   * the answer is the only thing it should be possible to give it. Null when
   * there is nothing to draw.
   *
   * Shared with the map's detail strip, so a control there is the same
   * control, with the same arguments and the same gate. */
  function actionsEl(actions) {
    const acts = (actions || []).filter(Boolean);
    if (!acts.length) return null;

    let armed = null;
    acts.forEach((a) => {
      if (!armed && a.slot && S.confirm[a.slot]) armed = a.slot;
    });
    if (armed) return confirmBar(armed, S.confirm[armed]);

    const strip = document.createElement('div');
    strip.className = 'agent-actions';
    acts.forEach((a) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'rowact' + (a.danger ? ' is-danger' : '');
      btn.textContent = a.text;
      if (a.title) btn.title = a.title;
      btn.addEventListener('click', a.run);
      strip.appendChild(btn);
    });
    return strip;
  }

  /* What one job row can do. Every argument is closed over here, at render
   * time, from this row's own record — a redraw four seconds later builds a
   * fresh closure over a fresh record and cannot retarget an old one. */
  function jobActions(j) {
    const jid = j.id;
    const label = jobTitle(j);
    const key = 'job|' + jid;
    const busy = j.status === 'running' || j.status === 'starting';
    const go = (opName, opts) => {
      const slot = key + '|' + opName;
      runOp(slot, opName, buildArgs(opName, { job_id: jid }),
            Object.assign({ label: label }, opts || {}));
    };
    const A = [];
    if (!j.focus) {
      A.push(rowact('job.focus', 'focus',
                    '"tell him to …" will mean this task',
                    false, key + '|job.focus', () => go('job.focus')));
    }
    if (busy) {
      A.push(rowact('job.stop', 'stop', 'terminate this task’s process group',
                    true, key + '|job.stop', () => go('job.stop')));
    }
    A.push(rowact('job.read', 'read', 'what this task last reported',
                  false, key + '|job.read',
                  () => go('job.read', { done: (e) => showRead(label, e) })));
    A.push(rowact('job.diff', 'diff', 'what it has changed on disk',
                  false, key + '|job.diff',
                  () => go('job.diff', { done: (e) => showDiff(label, e) })));
    if (!busy) {
      // The op refuses a running task anyway (`job_running`); not drawing the
      // button is an affordance, not the guard.
      A.push(rowact('job.undo', 'undo',
                    'throw away this task’s working-tree changes',
                    true, key + '|job.undo', () => go('job.undo')));
    }
    A.push(rowact('job.send', 'send', 'give it a follow-up instruction',
                  false, null,
                  () => selectTarget({ kind: 'job', id: String(jid),
                                       label: label, job: true })));
    return A;
  }

  /* What a single session row can do. Marking one private is the action
   * this panel exists to make possible: until now it could only be done
   * from inside the session itself (`ignis private`), which is exactly when
   * it does not occur to you — you think of it while looking at the board.
   *
   * Note which direction is gated, and keep it. Turning privacy ON only ever
   * removes Ignis's reach, so it happens on the first click. Turning it OFF
   * removes a protection the user deliberately placed, so the op makes the
   * row ask first.
   *
   * A PRIVATE ROW OFFERS EXACTLY ONE CONTROL — its own privacy, off. Not
   * read, not send: those are the two acts the mark exists to prevent,
   * `session.read` and `session.send` refuse them, and a button whose only
   * possible outcome is a refusal is a worse answer than no button. */
  function sessionActions(s, label) {
    if (!s.id) return [];
    const key = s.kind + '|' + s.id;
    const sess = { kind: s.kind, id: s.id };
    const go = (opName, extra, opts) => {
      const slot = key + '|' + opName;
      runOp(slot, opName,
            buildArgs(opName, Object.assign({ session: sess }, extra || {})),
            Object.assign({ label: label }, opts || {}));
    };
    if (s.private) {
      return [rowact('session.private', 'un-private',
                     'let Ignis read, quote and relay into this session again',
                     true, key + '|session.private',
                     () => go('session.private', { on: false }))];
    }
    return [
      rowact('session.private', 'private',
             'hands off: nothing stored, nothing spoken, no relaying in',
             false, key + '|session.private',
             () => go('session.private', { on: true })),
      rowact('session.read', 'read', 'what this session last said',
             false, key + '|session.read',
             () => go('session.read', null, { done: (e) => showRead(label, e) })),
      rowact('session.send', 'send', 'relay an instruction into this session',
             false, null,
             () => selectTarget({ kind: s.kind, id: s.id, label: label,
                                  job: false })),
      rowact('session.dismiss', 'dismiss',
             'set this record aside (kept in retired/, not deleted)',
             true, key + '|session.dismiss', () => go('session.dismiss')),
    ];
  }

  /* ------------------------------------------------------------------ *
   * The hierarchy (protocol §3.1, §3.6)
   *
   * Two flat lists — every task, then every session — is the one shape that
   * cannot answer the question you actually have in front of a board like
   * this: which of those sessions IS the task above it. The snapshot has
   * carried the answer since 2026-08-14 (`job.session_id` / `session.job`),
   * and this is the model both views read it through, so the tree on the
   * board and the graph on the map can never disagree about who spawned
   * what. Neither view derives anything of its own from the payload.
   * ------------------------------------------------------------------ */

  // How much a status wants you. The server ranks rows with the same intent
  // (JOB_ORDER, SESSION_ORDER); this applies it one level up, to projects.
  const URGENCY = {
    needs_input: 0, pending: 0, running: 1, starting: 1,
    failed: 2, idle: 3, done: 4, stopped: 4,
  };
  const urgency = (st) => (st in URGENCY ? URGENCY[st] : 3);

  function agentModel(a) {
    const jobs = (a && a.jobs) || [];
    const sessions = (a && a.sessions) || [];

    // Sessions by exact identity, so a task can find the one it runs as. A
    // folded row is excluded on purpose: it stands for several sessions and
    // can name none of them — the same reason it offers no actions.
    const byId = {};
    sessions.forEach((s) => {
      if (s.id && (s.count || 1) === 1) byId[s.kind + '|' + s.id] = s;
    });

    const projects = [];
    const index = {};
    /* Projects are keyed by NAME, not by directory. The same project reaches
     * this page under two paths — `/home/akhil/tts-amd` from a job record,
     * `/var/home/akhil/tts-amd` from a session record, because /home is a
     * symlink on this machine — and one project split into two columns is a
     * worse lie than two same-named projects sharing one. Every distinct dir
     * seen is kept, and the header shows them when they differ. */
    const project = (name, dir) => {
      const key = name || '?';
      let p = index[key];
      if (!p) {
        p = { key: key, name: key, dirs: [], tasks: [], sessions: [],
              rank: 9, updated: 0 };
        index[key] = p;
        projects.push(p);
      }
      if (dir && p.dirs.indexOf(dir) < 0) p.dirs.push(dir);
      return p;
    };
    const saw = (p, status, updated) => {
      p.rank = Math.min(p.rank, urgency(status));
      p.updated = Math.max(p.updated, updated || 0);
    };

    // Tasks first, so a session a task runs as is already spoken for by the
    // time the session loop reaches it.
    const claimed = {};
    jobs.forEach((j) => {
      const p = project(j.project, j.dir);
      const sess = j.session_id ? byId[j.agent + '|' + j.session_id] : null;
      if (sess) claimed[sess.kind + '|' + sess.id] = true;
      p.tasks.push({ job: j, session: sess || null });
      saw(p, j.status, j.status === 'running' || j.status === 'starting'
                       ? j.started || j.updated : j.updated);
    });

    sessions.forEach((s) => {
      if (claimed[s.kind + '|' + s.id]) return;   // drawn under its task
      // A session whose task is off the board (aged out, or past JOB_MAX)
      // still says whose it is — `job` rides in the row for exactly that.
      const p = project(s.project, s.dir);
      p.sessions.push(s);
      saw(p, s.status, s.updated);
    });

    projects.forEach((p) => {
      const bits = [];
      const n = (pred, list) => list.filter(pred)
        .reduce((t, x) => t + (x.count || 1), 0);
      const tasks = p.tasks.map((t) => t.job);
      const kids = p.tasks.map((t) => t.session).filter(Boolean);
      const all = tasks.concat(kids, p.sessions);
      const blocked = n((x) => x.status === 'needs_input', all);
      const working = n((x) => x.status === 'running'
                            || x.status === 'starting', all);
      const idle = n((x) => x.status === 'idle', all);
      if (blocked) bits.push(blocked + ' needs you');
      if (working) bits.push(working + ' working');
      if (idle) bits.push(idle + ' idle');
      if (!bits.length) bits.push(all.length + (all.length === 1 ? ' record' : ' records'));
      p.summary = bits.join(' · ');
      p.total = all.length;
    });

    // Most wanting first, then most recent. Array.prototype.sort is stable,
    // so a tie keeps the server's own ordering rather than inventing one.
    projects.sort((x, y) => (x.rank - y.rank) || (y.updated - x.updated));
    return { projects: projects };
  }

  /* One task row, with every argument closed over from this record. */
  function jobRowEl(j) {
    const flags = [];
    // A job whose runner is gone but whose record still says "running" died
    // without ignis-job.sh writing the ending — say so, because otherwise it
    // reads as a task that has been busy for hours.
    if (j.live === false) flags.push({ text: '· process gone' });
    if (j.perm === 'full') flags.push({ text: '· full permissions' });
    if (j.focus) flags.push({ text: '· focus', accent: true });
    // A task is Ignis's own dispatched job: it can be stopped (it has a
    // process group) and it can be made the default for vague references. It
    // is never "private" — that mark belongs to sessions the user owns, not
    // to work Ignis started himself.
    return agentRow({
      status: j.status,
      name: jobTitle(j),
      actions: jobActions(j),
      selected: targetKey() === 'job|' + j.id,
      onSelect: () => selectTarget({ kind: 'job', id: String(j.id),
                                     label: jobTitle(j), job: true }),
      flags: flags,
      meta: (j.name ? 'task ' + j.id + ' · ' : '') + j.agent + ' · '
            + (STATUS_WORD[j.status] || j.status),
      sub: j.prompt || j.last_message,
      // An active task is interesting for how long it has been at it; a
      // finished one for how long ago it ended.
      since: j.status === 'running' || j.status === 'starting'
        ? j.started || j.updated : j.updated,
      title: j.last_message || j.prompt || '',
    });
  }

  /* One session row. `opts.name` renames it for the case where the row sits
   * under its own task and repeating the project would say nothing. */
  function sessionRowEl(s, opts) {
    opts = opts || {};
    const n = s.count || 1;
    const folded = n > 1;
    const label = s.project || s.kind;
    const flags = [];
    if (s.private) flags.push({ text: '· private' });
    if (s.job && !opts.underTask) {
      flags.push({ text: '· ' + (s.job.name || 'task ' + s.job.id) });
    }
    return agentRow({
      status: s.status,
      // Inside a project group the project name says nothing — every row
      // under that header shares it. What distinguishes three claude
      // sessions in one project is which session each one is, so the row
      // wears its own id (and a group wears the kind it folds).
      name: opts.name || (folded ? s.kind + ' ×' + n
                          : (s.id || s.kind).slice(0, 8)),
      flags: flags,
      meta: s.kind + ' · ' + (STATUS_WORD[s.status] || s.status),
      sub: s.last_message,
      since: s.updated,
      selected: !folded && targetKey() === s.kind + '|' + s.id,
      // Private and folded rows are shown but never addressable.
      onSelect: (folded || s.private || !s.id) ? null
        : () => selectTarget({ kind: s.kind, id: s.id, label: label,
                               job: false }),
      actions: folded ? [] : sessionActions(s, label),
      title: (s.dir || '')
        + (s.private ? '\nprivate — Ignis leaves this session alone' : '')
        + (folded ? '\n' + n + ' sessions — newest shown'
          : s.id ? '\n' + s.id : ''),
    });
  }

  /* A folded group's "show them individually" line and, when open, the
   * member rows it stands for. Appended to `into`. */
  function foldedMembers(s, into) {
    const n = s.count || 1;
    const members = s.members || [];
    if (n <= 1 || !members.length) return;
    const key = s.kind + '|' + s.project + '|' + s.status;
    const open = !!S.agentExpanded[key];
    const label = s.project || s.kind;

    const more = document.createElement('div');
    more.className = 'agents-more is-link';
    more.textContent = open
      ? 'hide the ' + members.length + ' sessions'
      : 'show the ' + members.length
        + (members.length < n ? ' most recent' : '') + ' individually';
    more.addEventListener('click', () => {
      S.agentExpanded[key] = !open;
      renderAgents();
    });
    into.appendChild(more);
    if (!open) return;

    const branch = document.createElement('div');
    branch.className = 'agent-branch';
    members.forEach((m) => {
      // Expanded out of a group, each of these is now one exact session — so
      // it gets the actions and the selection the summary could not carry.
      const one = Object.assign({}, s, { id: m.id, count: 1,
                                         updated: m.updated });
      branch.appendChild(sessionRowEl(one, {
        name: (m.id || '').slice(0, 8) || '?',
      }));
    });
    into.appendChild(branch);
  }

  function projectHead(p) {
    const collapsed = !!S.projCollapsed[p.key];
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'proj-head';
    b.title = p.dirs.join('\n');
    b.setAttribute('aria-expanded', collapsed ? 'false' : 'true');

    const caret = document.createElement('span');
    caret.className = 'proj-caret';
    caret.textContent = collapsed ? '▸' : '▾';
    b.appendChild(caret);

    const name = document.createElement('span');
    name.className = 'proj-name';
    name.textContent = p.name;
    b.appendChild(name);

    const count = document.createElement('span');
    count.className = 'proj-count';
    count.textContent = p.summary;
    b.appendChild(count);

    b.addEventListener('click', () => {
      S.projCollapsed[p.key] = !collapsed;
      renderAgents();
    });
    return b;
  }

  /* Both views of the snapshot, always together: they are the same facts,
   * and a board that had moved on while the map still showed the old graph
   * would be worse than having only one of them. */
  function renderAgents() {
    renderBoard();
    renderMap();
  }

  function renderBoard() {
    const a = S.agents;
    const box = el.agents;
    box.textContent = '';

    if (!a) {
      el.agentsSummary.textContent = '';
      const p = document.createElement('div');
      p.className = 'agents-empty';
      p.textContent = S.ws ? 'Waiting for the first snapshot…' : 'Not connected.';
      box.appendChild(p);
      return;
    }

    const c = a.counts || {};
    const plural = (n, word) => n + ' ' + word + (n === 1 ? '' : 's');
    const bits = [];
    // Ordered by how much it wants you: a blocked session first, then work in
    // progress, then things merely alive.
    if (c.needs_input) bits.push(c.needs_input + ' needs you');
    if (c.jobs_pending) bits.push(c.jobs_pending + ' to confirm');
    if (c.jobs_active) bits.push(plural(c.jobs_active, 'task') + ' working');
    if (c.sessions_running) bits.push(plural(c.sessions_running, 'session') + ' active');
    if (c.sessions_idle) bits.push(c.sessions_idle + ' idle');
    // Say so when the board can no longer be trusted: "2 working" from a
    // socket that died an hour ago is worse than no number at all.
    const stale = S.conn !== 'live' ? ' · stale' : '';
    el.agentsSummary.textContent = (bits.length ? bits.join(' · ') : 'all quiet') + stale;

    const model = agentModel(a);

    model.projects.forEach((p) => {
      const wrap = document.createElement('div');
      wrap.className = 'agent-project';
      wrap.appendChild(projectHead(p));
      if (S.projCollapsed[p.key]) {
        box.appendChild(wrap);
        return;
      }

      const branch = document.createElement('div');
      branch.className = 'agent-branch';
      p.tasks.forEach((t) => {
        branch.appendChild(jobRowEl(t.job));
        // The edge that used to be invisible. A task and the session it runs
        // as are ONE process; before 2026-08-14 they were a row near the top
        // and an unrelated-looking row further down.
        if (!t.session) return;
        const sub = document.createElement('div');
        sub.className = 'agent-branch is-runs-as';
        const note = document.createElement('div');
        note.className = 'branch-note';
        note.textContent = 'runs as';
        sub.appendChild(note);
        sub.appendChild(sessionRowEl(t.session, {
          underTask: true,
          name: (t.session.id || '').slice(0, 8) || t.session.kind,
        }));
        branch.appendChild(sub);
      });

      p.sessions.forEach((s) => {
        // `count` > 1 is an aggregate row: several sessions of the same kind
        // in the same project and the same state, folded together exactly as
        // the spoken status report folds them. The age and the last message
        // belong to the most recently active one. A row action on a summary
        // would be a lie — "make this private" would mark exactly one of the
        // four — so a group offers expansion instead and the actions live on
        // the rows underneath.
        branch.appendChild(sessionRowEl(s));
        foldedMembers(s, branch);
      });

      wrap.appendChild(branch);
      box.appendChild(wrap);
    });

    if (!model.projects.length) {
      const p = document.createElement('div');
      p.className = 'agents-empty';
      p.textContent = 'Nothing running.';
      box.appendChild(p);
    }

    const hid = a.hidden || {};
    const older = (hid.jobs || 0) + (hid.sessions || 0);
    if (older) {
      const p = document.createElement('div');
      p.className = 'agents-more';
      p.textContent = older + ' older record' + (older === 1 ? '' : 's') + ' hidden.';
      box.appendChild(p);
    }

    // Records on disk that would not parse. Before this the panel simply
    // showed fewer sessions than existed and said nothing — two all-NUL
    // files sat in the registry for weeks that way. `agent-registry.sh
    // prune` quarantines them into registry-bad/, so this line clears
    // itself; `agent-registry.sh doctor` says which files they were.
    if (a.invalid) {
      const p = document.createElement('div');
      p.className = 'agents-bad';
      p.textContent =
        a.invalid + ' record' + (a.invalid === 1 ? '' : 's') +
        ' on disk could not be read — run `agent-registry.sh doctor`.';
      box.appendChild(p);
    }
  }

  // Ages only, on a local clock: re-rendering the whole panel is cheap (a
  // dozen rows) and keeps one code path for how a row looks.
  setInterval(() => {
    if (S.agents) renderAgents();
    // A card whose window has closed goes with the same tick; the server
    // drops it from the set too, but not before its own poll comes round.
    renderPending();
  }, AGE_TICK_MS);

  el.agentsRefresh.addEventListener('click', () => {
    if (!sendJSON({ t: 'agents' })) sys('warn', 'Not connected — cannot refresh.');
  });

  /* ------------------------------------------------------------------ *
   * The agent map (protocol §3.6)
   *
   * The board answers "what is running". The map answers "how does any of
   * it relate to the rest", which a list cannot: Ignis, the projects he can
   * reach, the tasks he dispatched into them, and — the edge that was
   * invisible until the snapshot carried it — the session each of those
   * tasks actually IS.
   *
   * Drawn by hand into SVG because `web/` has no build step and no
   * dependencies (§0), and a graph library would be both. The layout is the
   * simple tidy-tree: leaves take the next free row, a parent sits at the
   * midpoint of its children. That is exact for this shape (every node has
   * one parent) and fits in a screenful of code.
   *
   * It is a TAB, not an overlay: the talk bar, the composer and "Be quiet"
   * stay reachable underneath, and Esc keeps meaning "shut him up" rather
   * than "close the dialog".
   * ------------------------------------------------------------------ */

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const MAP_ROW = 40;      // node box height
  const MAP_GAP = 8;       // vertical space between leaves
  const MAP_HGAP = 44;     // horizontal space between columns
  const MAP_W = { 0: 104, 1: 178, 2: 248 };   // box width by depth (2 = deeper)

  function svgEl(tag, attrs) {
    const e = document.createElementNS(SVG_NS, tag);
    Object.keys(attrs || {}).forEach((k) => e.setAttribute(k, attrs[k]));
    return e;
  }

  /* Text is clipped in code rather than by an SVG clip path: a name cut at a
   * character boundary with an ellipsis reads; one sliced mid-glyph by a
   * clip rectangle looks like a rendering bug. */
  function fit(text, chars) {
    const s = String(text || '');
    return s.length <= chars ? s : s.slice(0, Math.max(1, chars - 1)) + '…';
  }

  const widthAt = (d) => MAP_W[d] || MAP_W[2];

  /* The graph, from the same model the board draws. Nothing here reads the
   * snapshot directly — see agentModel's note. */
  function mapNodes(model) {
    const sessionNode = (s, opts) => {
      opts = opts || {};
      const n = s.count || 1;
      const folded = n > 1;
      const label = s.project || s.kind;
      const key = folded ? 'group|' + s.kind + '|' + s.project + '|' + s.status
        : s.kind + '|' + s.id;
      const groupKey = s.kind + '|' + s.project + '|' + s.status;
      const node = {
        key: key,
        kind: 'session',
        name: opts.name || (folded ? s.kind + ' ×' + n : (s.id || '?').slice(0, 8)),
        meta: s.kind + ' · ' + (STATUS_WORD[s.status] || s.status)
              + (s.private ? ' · private' : ''),
        status: s.status,
        since: s.updated,
        body: s.last_message,
        title: (s.dir || '') + (s.id ? '\n' + s.id : ''),
        edge: opts.runs ? 'is-runs' : '',
        children: [],
        actions: (folded || s.private) ? [] : sessionActions(s, label),
      };
      // A folded group is one node that says how many it stands for, and
      // opens into them on a click — the same expansion the board offers,
      // through the same state, so the two views agree about what is open.
      if (folded) {
        node.title = n + ' sessions — expand to act on one';
        node.onPick = () => {
          S.agentExpanded[groupKey] = !S.agentExpanded[groupKey];
          renderAgents();
        };
        if (S.agentExpanded[groupKey]) {
          (s.members || []).forEach((m) => {
            node.children.push(sessionNode(
              Object.assign({}, s, { id: m.id, count: 1, updated: m.updated }),
              {}));
          });
        }
      } else if (s.private) {
        // Inert here for the same reason as on the board: addressing it is
        // the act the mark exists to prevent.
        node.title += '\nprivate — Ignis leaves this session alone';
      } else if (s.id) {
        node.target = { kind: s.kind, id: s.id, label: label, job: false };
      }
      return node;
    };

    const projects = model.projects.map((p) => {
      const kids = [];
      p.tasks.forEach((t) => {
        const j = t.job;
        const node = {
          key: 'job|' + j.id,
          kind: 'job',
          name: jobTitle(j),
          meta: 'task ' + j.id + ' · ' + j.agent + ' · '
                + (STATUS_WORD[j.status] || j.status)
                + (j.perm === 'full' ? ' · full' : ''),
          status: j.status,
          since: j.status === 'running' || j.status === 'starting'
            ? j.started || j.updated : j.updated,
          body: j.prompt || j.last_message,
          title: j.prompt || '',
          focus: !!j.focus,
          gone: j.live === false,
          children: [],
          actions: jobActions(j),
          target: { kind: 'job', id: String(j.id), label: jobTitle(j),
                    job: true },
        };
        if (t.session) {
          node.children.push(sessionNode(t.session, {
            runs: true,
            name: (t.session.id || '').slice(0, 8) || t.session.kind,
          }));
        }
        kids.push(node);
      });
      p.sessions.forEach((s) => kids.push(sessionNode(s, {})));
      return {
        key: 'proj|' + p.key,
        kind: 'proj',
        name: p.name,
        meta: p.summary,
        title: p.dirs.join('\n'),
        children: kids,
        actions: [],
      };
    });

    return {
      key: 'root',
      kind: 'root',
      name: 'IGNIS',
      meta: projects.length + (projects.length === 1 ? ' project' : ' projects'),
      title: 'this machine — everything below is reachable from here',
      children: projects,
      actions: [],
    };
  }

  /* Tidy tree, left to right. Returns every node in draw order and the size
   * of the drawing. */
  function layoutMap(root) {
    const colX = [0];
    for (let d = 1; d < 8; d += 1) colX[d] = colX[d - 1] + widthAt(d - 1) + MAP_HGAP;
    const flat = [];
    let cursor = 0;
    const walk = (n, d) => {
      n.d = d;
      n.w = widthAt(d);
      n.x = colX[d];
      flat.push(n);
      if (n.children.length) {
        n.children.forEach((c) => walk(c, d + 1));
        const kids = n.children;
        n.y = (kids[0].y + kids[kids.length - 1].y) / 2;
      } else {
        n.y = cursor;
        cursor += MAP_ROW + MAP_GAP;
      }
    };
    walk(root, 0);
    let right = 0;
    flat.forEach((n) => { right = Math.max(right, n.x + n.w); });
    return { nodes: flat, width: right, height: Math.max(cursor - MAP_GAP, MAP_ROW) };
  }

  function edgePath(a, b) {
    const x1 = a.x + a.w;
    const y1 = a.y + MAP_ROW / 2;
    const x2 = b.x;
    const y2 = b.y + MAP_ROW / 2;
    const mid = x1 + (x2 - x1) / 2;
    return 'M' + x1 + ',' + y1 + ' C' + mid + ',' + y1
      + ' ' + mid + ',' + y2 + ' ' + x2 + ',' + y2;
  }

  function mapNodeEl(n) {
    const cls = ['node'];
    if (S.mapPick === n.key) cls.push('is-selected');
    else if (n.target && targetKey() === n.target.kind + '|' + n.target.id) {
      cls.push('is-selected');
    }
    if (n.focus) cls.push('is-focus');
    if (n.gone) cls.push('is-gone');
    const act = n.target || n.onPick;
    if (!act && n.kind !== 'proj' && n.kind !== 'root') cls.push('is-inert');

    const g = svgEl('g', {
      class: cls.join(' '),
      transform: 'translate(' + n.x + ',' + n.y + ')',
    });
    const boxCls = 'n-box' + (n.kind === 'root' ? ' n-root'
      : n.kind === 'proj' ? ' n-proj' : '');
    g.appendChild(svgEl('rect', { class: boxCls, x: 0, y: 0,
                                  width: n.w, height: MAP_ROW, rx: 8 }));

    // A task is work IGNIS started; a session is one that was already there.
    // Same box, one mark — the graph would otherwise draw the distinction
    // only in the meta line, which is the line you read last.
    if (n.kind === 'job') {
      g.appendChild(svgEl('rect', { class: 'n-tag', x: 0, y: 9,
                                    width: 3, height: MAP_ROW - 18, rx: 1.5 }));
    }

    let tx = 12;
    if (n.status) {
      g.appendChild(svgEl('circle', { class: 'n-dot s-' + n.status,
                                      cx: 14, cy: MAP_ROW / 2, r: 4 }));
      tx = 26;
    }
    const age = n.since ? ago(n.since) : '';
    // Roughly 6.6 px per character at 12 px in the UI sans, 6 px at 10 px
    // mono. Approximate on purpose: this decides where to put an ellipsis,
    // and being a character out costs nothing.
    const room = n.w - tx - 12 - (age ? age.length * 6.5 + 8 : 0);
    const dim = n.status === 'idle' || n.status === 'done'
      || n.status === 'stopped';
    const name = svgEl('text', { class: 'n-name' + (dim ? ' dim' : ''),
                                 x: tx, y: 17 });
    name.textContent = fit(n.name, Math.max(4, Math.floor(room / 6.6)));
    g.appendChild(name);
    const meta = svgEl('text', { class: 'n-meta', x: tx, y: 30 });
    meta.textContent = fit(n.meta, Math.max(4, Math.floor((n.w - tx - 10) / 6)));
    g.appendChild(meta);
    if (age) {
      const t = svgEl('text', { class: 'n-age', x: n.w - 10, y: 17 });
      t.textContent = age;
      g.appendChild(t);
    }

    const title = svgEl('title', {});
    title.textContent = [n.name, n.meta, n.title, n.body]
      .filter(Boolean).join('\n');
    g.appendChild(title);

    // Every node can be inspected — that is what the strip below the graph
    // is for — but only one that carries an exact identity can be addressed.
    g.setAttribute('tabindex', '0');
    g.setAttribute('role', 'button');
    const pick = () => {
      S.mapPick = n.key;
      if (n.onPick) { n.onPick(); return; }
      if (n.target) selectTarget(n.target);
      else renderAgents();
    };
    g.addEventListener('click', pick);
    g.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(); }
    });
    return g;
  }

  // `k-` prefixed so a swatch cannot inherit an unrelated rule from this
  // page's single global stylesheet — `line` did exactly that.
  const LEGEND = [
    ['k-ok', 'working'],
    ['k-warn', 'needs you'],
    ['', 'idle'],
    ['k-task', 'a task Ignis dispatched'],
    ['k-focus', 'focus — “tell him to…” means this'],
    ['k-runs', 'runs as — one process, both rows'],
    ['k-gone', 'process gone'],
  ];

  function renderMapLegend() {
    if (el.mapLegend.childElementCount) return;   // static; built once
    LEGEND.forEach(([kind, text]) => {
      const s = document.createElement('span');
      const key = document.createElement('i');
      key.className = 'map-key' + (kind ? ' ' + kind : '');
      s.appendChild(key);
      const label = document.createElement('span');
      label.textContent = text;
      s.appendChild(label);
      el.mapLegend.appendChild(s);
    });
  }

  function renderMapDetail(nodes) {
    const box = el.mapDetail;
    box.textContent = '';
    const n = nodes.filter((x) => x.key === S.mapPick)[0];
    if (!n) { box.hidden = true; return; }
    box.hidden = false;

    const head = document.createElement('div');
    head.className = 'map-detail-head';
    const name = document.createElement('span');
    name.className = 'map-detail-name';
    name.textContent = n.name;
    head.appendChild(name);
    const meta = document.createElement('span');
    meta.className = 'map-detail-meta';
    meta.textContent = n.meta + (n.since ? ' · ' + ago(n.since) : '');
    head.appendChild(meta);
    box.appendChild(head);

    const body = n.body || n.title;
    if (body) {
      const p = document.createElement('div');
      p.className = 'map-detail-body';
      p.textContent = body;
      box.appendChild(p);
    }
    // The board's own action descriptors, rendered by the board's own
    // builder: a click here IS the click over there, including which of them
    // stops to ask first.
    const acts = actionsEl(n.actions || []);
    if (acts) box.appendChild(acts);
  }

  function renderMap() {
    const canvas = el.mapCanvas;
    // The graph is redrawn on every snapshot AND on every age tick, and
    // replacing the children resets the scroll box. A map you had scrolled
    // to the interesting corner would jump back to Ignis every 15 seconds.
    const sx = canvas.scrollLeft || 0;
    const sy = canvas.scrollTop || 0;
    canvas.textContent = '';
    renderMapLegend();

    if (!S.agents) {
      const p = document.createElement('div');
      p.className = 'map-empty';
      p.textContent = S.ws ? 'Waiting for the first snapshot…' : 'Not connected.';
      canvas.appendChild(p);
      el.mapDetail.hidden = true;
      return;
    }

    const root = mapNodes(agentModel(S.agents));
    if (!root.children.length) {
      const p = document.createElement('div');
      p.className = 'map-empty';
      p.textContent = 'Nothing running — no tasks, no tracked sessions.';
      canvas.appendChild(p);
      el.mapDetail.hidden = true;
      return;
    }

    const laid = layoutMap(root);
    const svg = svgEl('svg', {
      width: laid.width, height: laid.height,
      viewBox: '0 0 ' + laid.width + ' ' + laid.height,
      role: 'img', 'aria-label': 'Agents on this machine, as a graph',
    });
    // Edges under nodes, in one pass each: a line crossing a box would
    // otherwise depend on which parent happened to be drawn last.
    const edges = svgEl('g', {});
    laid.nodes.forEach((n) => {
      n.children.forEach((c) => {
        edges.appendChild(svgEl('path', {
          class: 'edge' + (c.edge ? ' ' + c.edge : '')
                 + (n.focus || c.focus ? ' is-focus' : ''),
          d: edgePath(n, c),
        }));
      });
    });
    svg.appendChild(edges);
    laid.nodes.forEach((n) => svg.appendChild(mapNodeEl(n)));
    canvas.appendChild(svg);
    canvas.scrollLeft = sx;
    canvas.scrollTop = sy;

    renderMapDetail(laid.nodes);
  }

  function setView(v) {
    S.view = v;
    el.log.hidden = v !== 'log';
    el.map.hidden = v !== 'map';
    el.followRow.hidden = v !== 'log';
    el.mapNote.hidden = v !== 'map';
    el.mapNote.textContent = 'click a node to address it';
    el.tabLog.classList.toggle('is-on', v === 'log');
    el.tabMap.classList.toggle('is-on', v === 'map');
    el.tabLog.setAttribute('aria-selected', String(v === 'log'));
    el.tabMap.setAttribute('aria-selected', String(v === 'map'));
    if (v === 'map') renderMap();
  }

  el.tabLog.addEventListener('click', () => setView('log'));
  el.tabMap.addEventListener('click', () => setView('map'));

  /* ------------------------------------------------------------------ *
   * The send box (protocol §3.4)
   *
   * `job.send` or `session.send`, decided by which kind of row is selected,
   * with the row's exact id and the typed instruction. The instruction is
   * prose because it is *for the agent*; the target is not, and that is the
   * whole distinction the command layer draws.
   * ------------------------------------------------------------------ */

  el.targetClear.addEventListener('click', clearTarget);

  el.targetForm.addEventListener('submit', (e) => {
    e.preventDefault();
    const t = S.target;
    if (!t) return;
    const body = el.targetText.value.trim();
    if (!body) return;
    const name = t.job ? 'job.send' : 'session.send';
    if (!haveOp(name)) {
      sys('warn', name + ' is not available to this page.');
      return;
    }
    const values = t.job
      ? { job_id: t.id, instruction: body, elevated: el.targetElev.checked }
      : { session: { kind: t.kind, id: t.id }, instruction: body };
    runOp('send', name, buildArgs(name, values), {
      label: t.label,
      done: (env) => {
        if (env.ok) {
          el.targetText.value = '';
          el.targetElev.checked = false;
          if (env.data && env.data.perm === 'full') {
            sys('warn', t.label + ' continues with FULL permissions.');
          }
        }
        reportOp(env);
      },
    });
  });

  /* ------------------------------------------------------------------ *
   * Dispatch (protocol §3.4)
   *
   * The form the composer made impossible. An elevated dispatch is gated by
   * the op, so the first press arms and asks; the second re-sends the same
   * arguments with the token, which is the only route that can reach
   * perm:"full".
   * ------------------------------------------------------------------ */

  function fillSelect(sel, options, placeholder) {
    const want = sel.value;
    sel.textContent = '';
    if (placeholder) {
      const o = document.createElement('option');
      o.value = '';
      o.textContent = placeholder;
      sel.appendChild(o);
    }
    options.forEach((opt) => {
      const o = document.createElement('option');
      o.value = opt.value;
      o.textContent = opt.text;
      if (opt.title) o.title = opt.title;
      sel.appendChild(o);
    });
    // Keep what the user had picked across a refresh of the list.
    if (want) sel.value = want;
  }

  function renderDispatch() {
    const ok = haveOp('job.dispatch');
    el.dispatchCard.hidden = !ok;
    if (!ok) return;
    // The agent choices are the catalogue's enum, not a list written here.
    const agents = (catArg('job.dispatch', 'agent') || {}).enum || ['claude'];
    fillSelect(el.dAgent, agents.map((a) => ({ value: a, text: a })), null);
    const when = catConfirmWhen('job.dispatch');
    el.dispatchNote.textContent = when ? 'confirms ' + when : '';
    renderProjectSelect();
  }

  function renderProjectSelect() {
    const list = S.projects || [];
    // Never a free-text project. `job.dispatch` takes a directory, and this
    // is the only place the page learns which ones exist.
    fillSelect(el.dProject,
               list.map((p) => ({ value: p.dir, text: p.name, title: p.dir })),
               list.length ? 'project…' : 'no projects known');
  }

  el.dispatchForm.addEventListener('submit', (e) => {
    e.preventDefault();
    const instruction = el.dInstruction.value.trim();
    if (!instruction) return;
    const values = {
      agent: el.dAgent.value,
      project_dir: el.dProject.value,
      instruction: instruction,
      elevated: el.dElevated.checked,
    };
    // No `label`: the confirmation's structured summary carries the codename
    // the task was reserved under, and naming it is the whole point of
    // arming before the click ("Start Rydia on tts-amd with FULL…").
    runOp('dispatch', 'job.dispatch', buildArgs('job.dispatch', values), {
      done: (env) => {
        if (env.ok) {
          const d = env.data;
          el.dInstruction.value = '';
          el.dElevated.checked = false;
          appendLine('sys', 'dispatch',
                     'task ' + d.job_id + ' — ' + d.name + ' · ' + d.agent
                     + ' · ' + d.project + ' · ' + d.perm + ' permissions',
                     null);
          return;
        }
        if (env.error && env.error.code === 'project_required') {
          // Never silently defaulted: 2026-07-20, three dispatches about
          // other repos landed in this one and one agent invented a feature
          // rather than admit the mismatch.
          sys('warn', 'Pick a project — a dispatch never guesses one.');
          return;
        }
        reportOp(env);
      },
    });
  });

  /* ------------------------------------------------------------------ *
   * Reminders (protocol §3.4)
   * ------------------------------------------------------------------ */

  function inWords(seconds) {
    const s = Math.max(0, Math.round(seconds));
    if (s < 60) return 'in ' + s + 's';
    if (s < 3600) return 'in ' + Math.round(s / 60) + 'm';
    return 'in ' + (s / 3600).toFixed(1) + 'h';
  }

  function refreshReminders() {
    if (!haveOp('reminder.list')) return;
    runOp('reminders', 'reminder.list', {}, {
      done: (env) => {
        if (!env.ok) {
          reportOp(env);
          return;
        }
        S.reminders = env.data.reminders || [];
        renderReminders();
      },
    });
  }

  function renderReminders() {
    const box = el.reminders;
    box.textContent = '';
    const list = S.reminders;
    el.remindersCard.hidden = !haveOp('reminder.create');
    if (!list) {
      el.remindersSummary.textContent = '';
      return;
    }
    el.remindersSummary.textContent =
      list.length ? list.length + ' pending' : 'none pending';
    const now = Date.now() / 1000;
    list.forEach((r) => {
      const unit = r.unit;
      const row = document.createElement('div');
      row.className = 'item';

      const main = document.createElement('span');
      main.className = 'item-main';
      main.textContent = r.text || '(a bare timer)';
      main.title = unit;
      row.appendChild(main);

      const when = document.createElement('span');
      when.className = 'item-when';
      when.textContent = inWords((r.due || 0) - now);
      row.appendChild(when);

      if (haveOp('reminder.cancel')) {
        const x = document.createElement('button');
        x.type = 'button';
        x.className = 'rowact is-danger';
        x.textContent = 'cancel';
        x.title = 'stop ' + unit;
        // `units` is a list of EXACT unit names; "cancel the stretch one" is
        // bind()'s job on the voice path and never crosses this boundary.
        x.addEventListener('click', () => {
          runOp('reminder|' + unit, 'reminder.cancel',
                buildArgs('reminder.cancel', { units: [unit] }), {
                  done: (env) => {
                    reportOp(env);
                    refreshReminders();
                  },
                });
        });
        row.appendChild(x);
      }
      box.appendChild(row);
    });
    if (!list.length) {
      const p = document.createElement('div');
      p.className = 'agents-empty';
      p.textContent = 'Nothing pending.';
      box.appendChild(p);
    }
  }

  el.remindersRefresh.addEventListener('click', refreshReminders);

  el.remindForm.addEventListener('submit', (e) => {
    e.preventDefault();
    const mins = Number(el.rMins.value);
    if (!isFinite(mins) || mins <= 0) return;
    const values = { seconds: Math.round(mins * 60),
                     text: el.rText.value.trim() };
    const args = buildArgs('reminder.create', values);
    runOp('remind', 'reminder.create', args, {
      done: (env) => {
        if (env.ok) {
          el.rText.value = '';
          sys('info', 'Reminder set ' + inWords(env.data.seconds) + '.');
          refreshReminders();
          return;
        }
        reportOp(env);
      },
    });
  });

  /* ------------------------------------------------------------------ *
   * Machine: agent speech, and the project list (protocol §3.4)
   *
   * NOTE which "cancel" this panel does NOT offer. `speech.cancel` is in the
   * catalogue and it runs hush.sh — the LOCAL speech path. It does not touch
   * this server's speech queue or its SNAC connection, which are cancelled
   * in-process by {"t":"cancel"} (§7). "Be quiet" on this page is and stays
   * that message; wiring a catalogue-driven button to the op would look
   * identical and do nothing audible here.
   * ------------------------------------------------------------------ */

  function setVoicemode(on) {
    runOp('voicemode', 'voicemode.set', buildArgs('voicemode.set', { on: on }), {
      done: (env) => {
        if (!env.ok) {
          reportOp(env);
          return;
        }
        // The flag this op writes is the SAME file the server uses as its
        // presence flag, so turning speech off with a tab open silences every
        // producer on the machine until something re-creates it. Say so:
        // "the machine went quiet" has already cost an evening.
        sys(on ? 'info' : 'warn',
            on ? 'Agent speech is on.'
               : 'Agent speech is OFF — nothing on this machine will speak '
                 + 'until it is turned back on, or a tab reconnects.');
      },
    });
  }

  el.vmOn.addEventListener('click', () => setVoicemode(true));
  el.vmOff.addEventListener('click', () => setVoicemode(false));

  function refreshProjects() {
    if (!haveOp('projects.list')) return;
    runOp('projects', 'projects.list', {}, {
      done: (env) => {
        if (!env.ok) {
          reportOp(env);
          return;
        }
        S.projects = env.data.projects || [];
        renderProjects();
        renderProjectSelect();
      },
    });
  }

  function renderProjects() {
    const box = el.projects;
    box.textContent = '';
    (S.projects || []).forEach((p) => {
      const row = document.createElement('div');
      row.className = 'item';
      const main = document.createElement('span');
      main.className = 'item-main';
      main.textContent = p.name;
      main.title = p.dir;
      row.appendChild(main);
      const dir = document.createElement('span');
      dir.className = 'item-dir';
      dir.textContent = p.dir;
      row.appendChild(dir);
      box.appendChild(row);
    });
    if (!(S.projects || []).length) {
      const q = document.createElement('div');
      q.className = 'agents-empty';
      q.textContent = S.projects ? 'None on record.' : 'Not loaded.';
      box.appendChild(q);
    }
  }

  el.projectsRefresh.addEventListener('click', refreshProjects);

  /* Everything the catalogue decides: which panels exist at all, the agent
   * picker's choices, and the range the reminder field accepts. */
  function applyCatalog() {
    renderDispatch();
    const secs = catArg('reminder.create', 'seconds');
    if (secs) {
      if (typeof secs.minimum === 'number') {
        el.rMins.min = String(Math.max(1, Math.ceil(secs.minimum / 60)));
      }
      if (typeof secs.maximum === 'number') {
        el.rMins.max = String(Math.floor(secs.maximum / 60));
      }
    }
    el.remindersCard.hidden = !haveOp('reminder.create');
    el.voicemodeRow.hidden = !haveOp('voicemode.set');
    el.projectsRow.hidden = !haveOp('projects.list');
    el.machineCard.hidden = !(haveOp('voicemode.set') || haveOp('projects.list'));
    renderReminders();
    renderProjects();
    renderTarget();
    renderAgents();
  }

  /* ------------------------------------------------------------------ *
   * Audio graph
   * ------------------------------------------------------------------ */

  async function buildAudio() {
    // Both contexts are created inside the click handler, which is what
    // satisfies the autoplay policy: an AudioContext constructed without a
    // user gesture starts suspended and silently plays nothing.
    if (!S.capCtx) {
      S.capCtx = new (window.AudioContext || window.webkitAudioContext)({
        sampleRate: CAPTURE_RATE,
        latencyHint: 'interactive',
      });
      await S.capCtx.audioWorklet.addModule('worklet-capture.js');
      S.capNode = new AudioWorkletNode(S.capCtx, 'ignis-capture', {
        numberOfInputs: 1,
        numberOfOutputs: 0,
        channelCount: 1,
        channelCountMode: 'explicit',
        channelInterpretation: 'speakers',
      });
      S.capNode.port.onmessage = onCaptureMessage;
    }
    if (S.capCtx.state === 'suspended') await S.capCtx.resume();

    if (!S.playCtx) {
      S.playCtx = new (window.AudioContext || window.webkitAudioContext)({
        sampleRate: PLAYBACK_RATE,
        latencyHint: 'interactive',
      });
      await S.playCtx.audioWorklet.addModule('worklet-playback.js');
      S.playNode = new AudioWorkletNode(S.playCtx, 'ignis-playback', {
        numberOfInputs: 0,
        numberOfOutputs: 1,
        outputChannelCount: [1], // mono; the graph up-mixes to the device
      });
      S.playNode.port.onmessage = onPlaybackMessage;
      S.playNode.connect(S.playCtx.destination);
    }
    if (S.playCtx.state === 'suspended') await S.playCtx.resume();

    if (S.capCtx.sampleRate !== CAPTURE_RATE) {
      sys(
        'error',
        'Capture context is ' + S.capCtx.sampleRate + ' Hz, not 16000 — STT will be wrong.'
      );
    }
    if (S.playCtx.sampleRate !== PLAYBACK_RATE) {
      sys(
        'error',
        'Playback context is ' + S.playCtx.sampleRate + ' Hz, not 24000 — his voice will be pitched.'
      );
    }

    await openMic(S.deviceId);
  }

  async function openMic(deviceId) {
    // Constraints are fixed by protocol §1. autoGainControl stays false:
    // the fixed-gain Blue mic pumps the AEC residual with AGC on, which is
    // the same reason PipeWire's echo-cancel args disable the gain controls.
    const audio = {
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: false,
      channelCount: 1,
    };
    if (deviceId) audio.deviceId = { exact: deviceId };

    const stream = await navigator.mediaDevices.getUserMedia({ audio });

    // Swap atomically-ish: build the new source before tearing down the old
    // one so a failed device change leaves the working mic in place.
    if (S.micSource) {
      try {
        S.micSource.disconnect();
      } catch (e) {
        /* already gone */
      }
    }
    if (S.micStream) S.micStream.getTracks().forEach((t) => t.stop());

    S.micStream = stream;
    S.micSource = S.capCtx.createMediaStreamSource(stream);
    S.micSource.connect(S.capNode);

    const track = stream.getAudioTracks()[0];
    if (track) {
      S.deviceId = track.getSettings ? track.getSettings().deviceId || null : null;
      track.addEventListener('ended', () => {
        setMicNote('Microphone track ended — the device went away.', 'error');
      });
      track.addEventListener('mute', () => {
        setMicNote('Microphone muted by the system.', 'error');
      });
      track.addEventListener('unmute', () => setMicNote('', ''));
      sys('info', 'Mic: ' + (track.label || 'unnamed device'));
    }

    S.silentFrames = 0;
    S.quietFrames = 0;
    setMicNote('', '');
    await refreshDevices();
  }

  async function refreshDevices() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) return;
    let list;
    try {
      list = await navigator.mediaDevices.enumerateDevices();
    } catch (e) {
      return;
    }
    const inputs = list.filter((d) => d.kind === 'audioinput');
    if (!inputs.length) return;
    el.deviceRow.hidden = false;
    el.device.textContent = '';
    inputs.forEach((d) => {
      const o = document.createElement('option');
      o.value = d.deviceId;
      o.textContent = d.label || 'Input ' + d.deviceId.slice(0, 6);
      if (S.deviceId && d.deviceId === S.deviceId) o.selected = true;
      el.device.appendChild(o);
    });
  }

  function teardownAudio() {
    if (S.micStream) {
      S.micStream.getTracks().forEach((t) => t.stop());
      S.micStream = null;
    }
    if (S.micSource) {
      try {
        S.micSource.disconnect();
      } catch (e) {
        /* noop */
      }
      S.micSource = null;
    }
    flushPlayback();
    if (S.capCtx) {
      S.capCtx.close().catch(() => {});
      S.capCtx = null;
      S.capNode = null;
    }
    if (S.playCtx) {
      S.playCtx.close().catch(() => {});
      S.playCtx = null;
      S.playNode = null;
    }
    S.level = 0;
    S.peak = 0;
    S.peakHold = 0;
  }

  /* ------------------------------------------------------------------ *
   * Capture worklet -> here. This is the clock.
   * ------------------------------------------------------------------ */

  function onCaptureMessage(ev) {
    const m = ev.data;
    if (!m) return;

    if (m.type === 'rate-mismatch') {
      sys('error', 'Capture worklet is running at ' + m.sampleRate + ' Hz, not 16000.');
      return;
    }
    if (m.type !== 'frame') return;

    S.lastFrameAt = Date.now();
    S.level = m.rms;
    S.peak = m.peak;

    micWatchdog(m.peak);

    // Transmit only when we should. In ptt mode the server ignores frames
    // outside a ptt window anyway (§3), but not sending them keeps the
    // segmenter's input clean and saves the round trip.
    if (
      S.transmitting &&
      S.ws &&
      S.ws.readyState === WebSocket.OPEN &&
      S.ws.bufferedAmount < MAX_BUFFERED
    ) {
      S.ws.send(m.pcm.buffer);
    }

    heartbeatTick();
  }

  function micWatchdog(peak) {
    if (peak === 0) {
      S.silentFrames += 1;
      S.quietFrames += 1;
    } else if (peak < NEAR_SILENCE_PEAK) {
      S.silentFrames = 0;
      S.quietFrames += 1;
    } else {
      S.silentFrames = 0;
      S.quietFrames = 0;
      if (S.micWarning) setMicNote('', '');
      return;
    }

    if (S.silentFrames === DEAD_SILENCE_FRAMES) {
      // Exact zeros for seconds is not a quiet room — it is the USB mic
      // wedge (see the blue-mic-hardware-mute note). Naming the fix here is
      // the entire reason the meter exists.
      setMicNote('Mic is streaming digital silence — it is wedged. Replug it.', 'error');
    } else if (S.quietFrames === NEAR_SILENCE_FRAMES) {
      setMicNote('No input above -80 dBFS for 10 s — check the mic.', 'warn');
    }
  }

  function heartbeatTick() {
    if (!S.ws || S.ws.readyState !== WebSocket.OPEN) return;

    S.framesSincePing += 1;
    if (S.framesSincePing >= PING_EVERY) {
      S.framesSincePing = 0;
      S.awaitingPong = true;
      S.framesSincePong = 0;
      sendJSON({ t: 'ping' });
    }

    if (S.awaitingPong) {
      S.framesSincePong += 1;
      if (S.framesSincePong >= PONG_DEADLINE) {
        // Half-open socket: TCP has not noticed, but nothing is coming back.
        // Close it so onclose drives the normal backoff path.
        S.awaitingPong = false;
        sys('warn', 'No pong — the connection is half-open. Reconnecting.');
        try {
          S.ws.close(4000, 'heartbeat');
        } catch (e) {
          /* noop */
        }
      }
    }
  }

  // Backstop for the case the audio clock itself stops (device removed, the
  // context got suspended by the OS). A 5 s interval is coarse enough that
  // background-tab throttling barely matters, and it only acts when the
  // audio clock has actually stalled.
  setInterval(() => {
    if (!S.wantConnected || !S.capCtx) return;
    const stalled = Date.now() - S.lastFrameAt > 3000;
    if (!stalled) return;
    setMicNote('No audio frames from the capture worklet for 3 s.', 'error');
    if (S.capCtx.state === 'suspended') S.capCtx.resume().catch(() => {});
    heartbeatTick();
  }, 5000);

  /* ------------------------------------------------------------------ *
   * Playback worklet -> here
   * ------------------------------------------------------------------ */

  function onPlaybackMessage(ev) {
    const m = ev.data;
    if (!m) return;
    if (m.type === 'status') {
      S.bufferMs = m.ms;
      S.underruns = m.underruns;
      S.overflows = m.overflows;
      el.buffer.textContent = Math.round(m.ms) + ' ms';
      el.buffer.classList.toggle('warn', m.ms > 400);
      el.glitches.textContent = m.underruns + ' / ' + m.overflows;
      el.glitches.classList.toggle('warn', m.underruns > 0 || m.overflows > 0);
    } else if (m.type === 'drained') {
      // Audio really finished. The server's `state` message is authoritative
      // for the pill, but this is what makes it flip the instant the last
      // sample leaves rather than when the last byte arrived.
      S.speaking = false;
      renderPills();
    }
  }

  /* ------------------------------------------------------------------ *
   * Input controls
   * ------------------------------------------------------------------ */

  function setTransmit(on) {
    if (on === S.transmitting) return;
    S.transmitting = on;
    if (!on && S.capNode) {
      // Drop the partially-filled frame so the next talk burst starts on a
      // clean 512-sample boundary.
      S.capNode.port.postMessage({ type: 'reset' });
    }
    renderMode();
  }

  function pttDown() {
    if (S.mode !== 'ptt' || S.pttDown) return;
    if (!S.ws || S.ws.readyState !== WebSocket.OPEN) return;
    S.pttDown = true;
    setTransmit(true);
    sendJSON({ t: 'ptt', on: true });
  }

  function pttUp() {
    if (!S.pttDown) return;
    S.pttDown = false;
    setTransmit(false);
    sendJSON({ t: 'ptt', on: false });
  }

  el.ptt.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    // Capture the pointer so releasing outside the button still ends the
    // burst — otherwise a drag off the button leaves the mic hot.
    if (el.ptt.setPointerCapture) {
      try {
        el.ptt.setPointerCapture(e.pointerId);
      } catch (err) {
        /* noop */
      }
    }
    pttDown();
  });
  el.ptt.addEventListener('pointerup', pttUp);
  el.ptt.addEventListener('pointercancel', pttUp);
  el.ptt.addEventListener('lostpointercapture', pttUp);

  function isTyping(target) {
    if (!target) return false;
    const tag = target.tagName;
    return tag === 'INPUT' || tag === 'TEXTAREA' || target.isContentEditable;
  }

  window.addEventListener('keydown', (e) => {
    if (e.code === 'Escape') {
      doCancel();
      return;
    }
    if (e.code !== 'Space') return;
    // Space on a focused button would activate it; space in the composer is
    // a space. Only the bare page holds the mic.
    if (isTyping(e.target) || (e.target && e.target.tagName === 'BUTTON')) return;
    if (e.repeat) return; // auto-repeat must not re-trigger the edge
    e.preventDefault(); // stop the page scrolling under the user
    pttDown();
  });

  window.addEventListener('keyup', (e) => {
    if (e.code !== 'Space') return;
    if (isTyping(e.target) || (e.target && e.target.tagName === 'BUTTON')) return;
    e.preventDefault();
    pttUp();
  });

  // A tab that loses focus mid-hold never gets the keyup. Release the mic
  // rather than transmit the room until the user comes back.
  window.addEventListener('blur', pttUp);
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) pttUp();
  });

  el.openmic.addEventListener('change', () => {
    S.mode = el.openmic.checked ? 'openmic' : 'ptt';
    sendJSON({ t: 'mode', mode: S.mode });
    if (S.mode === 'openmic') {
      S.pttDown = false;
      setTransmit(true);
    } else {
      setTransmit(false);
    }
    renderMode();
    sys('info', 'Input mode: ' + S.mode);
  });

  function doCancel() {
    if (!S.ws || S.ws.readyState !== WebSocket.OPEN) return;
    sendJSON({ t: 'cancel' });
    // Flush locally too, without waiting for the server's {"t":"flush"}.
    // The round trip is short but the point of a "be quiet" button is that
    // it is instant; the server's flush then arrives and is a no-op.
    flushPlayback();
    S.speaking = false;
    renderPills();
  }

  el.cancel.addEventListener('click', doCancel);

  el.compose.addEventListener('submit', (e) => {
    e.preventDefault();
    const body = el.text.value.trim();
    if (!body) return;
    if (!sendJSON({ t: 'text', body })) {
      sys('warn', 'Not connected — message not sent.');
      return;
    }
    el.text.value = '';
  });

  el.device.addEventListener('change', () => {
    const id = el.device.value;
    openMic(id).catch((err) => {
      sys('error', 'Could not open that input: ' + err.message);
    });
  });

  /* ------------------------------------------------------------------ *
   * Connect / disconnect
   * ------------------------------------------------------------------ */

  el.connect.addEventListener('click', async () => {
    el.connect.disabled = true;
    try {
      await buildAudio();
    } catch (err) {
      el.connect.disabled = false;
      setConn('closed', 'Microphone unavailable');
      sys('error', 'Could not start audio: ' + (err && err.message ? err.message : err));
      return;
    }
    S.wantConnected = true;
    S.attempt = 0;
    el.disconnect.disabled = false;
    document.body.dataset.started = '1';
    if (S.mode === 'openmic') setTransmit(true);
    openSocket();
  });

  el.disconnect.addEventListener('click', () => {
    S.wantConnected = false;
    setTransmit(false);
    closeSocket(1000, 'user');
    teardownAudio();
    el.connect.disabled = false;
    el.disconnect.disabled = true;
    document.body.dataset.started = '';
    setConn('idle', 'Not connected');
    S.session = null;
    S.listening = S.thinking = S.speaking = false;
    renderPills();
    sys('info', 'Disconnected — Ignis is now deaf and mute (presence flag cleared).');
  });

  // A reload must not leave the server talking into a dead socket or the
  // presence flag set. A clean close makes the server's last-session
  // teardown immediate instead of waiting for a heartbeat to fail.
  window.addEventListener('pagehide', () => {
    S.wantConnected = false;
    closeSocket(1001, 'unload');
  });

  /* ------------------------------------------------------------------ *
   * Boot
   * ------------------------------------------------------------------ */

  setConn('idle', 'Not connected');
  renderPills();
  renderMode();
  setView(S.view);
  renderAgents();
  // The op-driven panels stay hidden until {"t":"ops"} says which of them
  // this page may actually invoke.
  renderTarget();
  renderReminders();
  renderProjects();
  el.disconnect.disabled = true;

  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    setConn('closed', 'No microphone API');
    el.connect.disabled = true;
    sys('error', 'This browser exposes no getUserMedia — a secure context is required.');
  }

  sys('info', 'Ready. Click Connect to grant the microphone and open the session.');
})();

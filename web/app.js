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
    agentExpanded: {},
    // The armed row-action confirmation, if any: {id, op, kind, target,
    // summary, label}. Exactly one at a time — a second gated click supersedes
    // the first, and the server's token is single-use either way.
    agentConfirm: null,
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
        appendLine(
          'heard' + (m.source === 'typed' ? ' typed' : ''),
          m.source === 'typed' ? 'typed' : 'heard',
          m.text || '',
          badge
        );
        // A new utterance ends the previous streamed reply, whatever the
        // server said about `final`.
        S.replyEl = null;
        S.replyText = '';
        break;
      }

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
        showPending(m);
        break;

      case 'agents':
        S.agents = m;
        renderAgents();
        break;

      case 'agent-confirm':
        // The server armed a one-shot token for a destructive row action and
        // is asking the row to put the question. Nothing has been done yet.
        S.agentConfirm = {
          id: m.id,
          op: m.op,
          kind: m.kind,
          target: m.target,
          summary: m.summary || m.op,
          label: m.target,
        };
        renderAgents();
        // The token expires server-side; drop our copy on the same clock so
        // a stale question does not sit on the board looking live.
        if (S.agentConfirmTimer) clearTimeout(S.agentConfirmTimer);
        S.agentConfirmTimer = setTimeout(() => {
          if (S.agentConfirm && S.agentConfirm.id === m.id) {
            S.agentConfirm = null;
            renderAgents();
          }
        }, (m.ttl || 20) * 1000);
        break;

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
   * Pending confirmations (protocol §3 "pending", migration doc §5.8)
   * ------------------------------------------------------------------ */

  function showPending(m) {
    if (!m.id) return;
    if (document.getElementById('pending-' + m.id)) return;

    // If a button currently has focus, a keystroke already on its way would
    // land on whatever button occupies that spot next. Drop focus so the
    // arriving card cannot inherit it.
    if (document.activeElement && document.activeElement.tagName === 'BUTTON') {
      document.activeElement.blur();
    }

    const card = document.createElement('div');
    card.className = 'pending-card ' + (m.kind || '');
    card.id = 'pending-' + m.id;

    const head = document.createElement('div');
    head.className = 'pending-head';
    head.textContent =
      m.kind === 'elevation'
        ? 'Confirm elevated permissions'
        : m.kind === 'undo'
          ? 'Confirm undo'
          : 'Confirmation required';
    card.appendChild(head);

    const body = document.createElement('div');
    body.className = 'pending-body';
    body.textContent = m.summary || '(no summary provided)';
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

    el.pending.appendChild(card);

    setTimeout(() => {
      yes.disabled = false;
      note.textContent = 'Click Confirm — this is deliberately not keyboard-focused.';
    }, CONFIRM_ARM_MS);

    yes.addEventListener('click', () => {
      sendJSON({ t: 'confirm', id: m.id });
      appendLine('sys', 'confirmed', head.textContent + ' — ' + (m.summary || ''), null);
      card.remove();
    });

    // The protocol has no "reject" message; dismissing just clears the card
    // locally and lets the server's own pending window expire.
    no.addEventListener('click', () => {
      sys('info', 'Dismissed pending ' + m.id + ' (server-side timeout still applies).');
      card.remove();
    });
  }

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

  /* What clicking a row puts in the composer. These are the controller's own
   * phrasings ("tell Locke to …", "tell the claude session in X to …"), so
   * whatever the user types after it routes the way they expect — the row is
   * a shortcut for addressing, never an action of its own. */
  function jobAddress(j) {
    return 'tell ' + jobTitle(j) + ' to ';
  }

  function sessionAddress(s) {
    return 'tell the ' + s.kind + ' session in ' + s.project + ' to ';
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

    // A row with no address is one Ignis has been told not to touch: it still
    // reports itself on the board, but offering "tell it to …" would be an
    // invitation to a command he is going to refuse.
    if (o.address) {
      b.addEventListener('click', () => {
        el.text.value = o.address;
        el.text.focus();
        el.text.setSelectionRange(el.text.value.length, el.text.value.length);
      });
    } else {
      b.classList.add('agent-inert');
      // Still a row, still readable, still carries its tooltip — but out of
      // the tab order and announced as unavailable, because there is nothing
      // behind it to activate. `disabled` would suppress the tooltip in some
      // engines, which is the one thing the row still has to say.
      b.setAttribute('aria-disabled', 'true');
      b.tabIndex = -1;
    }

    // No actions: the row is the whole thing, as it was before row actions
    // existed. Returning the bare button keeps that case byte-identical.
    if (!o.actions || !o.actions.length) return b;

    const wrap = document.createElement('div');
    wrap.className = 'agent-wrap';
    wrap.appendChild(b);

    const armed = S.agentConfirm;
    const isArmed =
      armed && armed.kind === o.opKind && armed.target === o.opId;

    if (isArmed) {
      // The row asks its own question, in place. Nothing has happened on the
      // server yet — it has only armed a token bound to this op and target.
      const bar = document.createElement('div');
      bar.className = 'agent-confirm';
      const q = document.createElement('span');
      q.className = 'q';
      q.textContent = capitalize(armed.summary) + '?';
      bar.appendChild(q);
      const yes = document.createElement('button');
      yes.type = 'button';
      yes.className = 'rowact is-confirm';
      yes.textContent = 'confirm';
      yes.addEventListener('click', () => {
        sendAgentOp(armed.op, armed.kind, armed.target, armed.label, armed.id);
        S.agentConfirm = null;
        renderAgents();
      });
      const no = document.createElement('button');
      no.type = 'button';
      no.className = 'rowact';
      no.textContent = 'cancel';
      no.addEventListener('click', () => {
        // Purely local: an unredeemed token expires on its own, and there is
        // nothing to undo because nothing was done.
        S.agentConfirm = null;
        renderAgents();
      });
      bar.appendChild(yes);
      bar.appendChild(no);
      wrap.appendChild(bar);
      return wrap;
    }

    const strip = document.createElement('div');
    strip.className = 'agent-actions';
    o.actions.forEach((a) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'rowact' + (a.danger ? ' is-danger' : '');
      btn.textContent = a.text;
      if (a.title) btn.title = a.title;
      btn.addEventListener('click', () =>
        sendAgentOp(a.op, o.opKind, o.opId, o.name)
      );
      strip.appendChild(btn);
    });
    wrap.appendChild(strip);
    return wrap;
  }

  function capitalize(s) {
    return s ? s.charAt(0).toUpperCase() + s.slice(1) : s;
  }

  /* One message for every row action. `confirm` is absent on the first
   * click: the server answers a gated op with {"t":"agent-confirm"} and the
   * row asks the question. Sending it again WITH the id it issued is what
   * executes. See protocol §3 "agent-op". */
  function sendAgentOp(op, kind, id, label, confirm) {
    const msg = { t: 'agent-op', op, kind, id, label };
    if (confirm) msg.confirm = confirm;
    if (!sendJSON(msg)) sys('warn', 'Not connected — cannot do that.');
  }

  /* What a single session row can do. Marking one private is the action
   * this panel exists to make possible: until now it could only be done
   * from inside the session itself (`ignis private`), which is exactly when
   * it does not occur to you — you think of it while looking at the board.
   *
   * Note which direction is gated. Turning privacy ON only ever removes
   * Ignis's reach, so it happens on the first click. Turning it OFF removes
   * a protection the user deliberately placed, so the server makes the row
   * ask first. */
  function sessionActions(s) {
    if (!s.id) return [];
    const acts = [];
    if (s.private) {
      acts.push({
        op: 'private-off', text: 'un-private', danger: true,
        title: 'let Ignis quote, speak about and relay into this session again',
      });
    } else {
      acts.push({
        op: 'private-on', text: 'private',
        title: 'hands off: nothing stored, nothing spoken, no relaying in',
      });
    }
    acts.push({
      op: 'dismiss', text: 'dismiss', danger: true,
      title: 'set this record aside (kept in retired/, not deleted)',
    });
    return acts;
  }

  function groupLabel(text) {
    const d = document.createElement('div');
    d.className = 'agent-group';
    d.textContent = text;
    return d;
  }

  function renderAgents() {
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

    const jobs = a.jobs || [];
    const sessions = a.sessions || [];

    if (jobs.length) {
      box.appendChild(groupLabel('tasks'));
      jobs.forEach((j) => {
        const flags = [];
        // A job whose runner is gone but whose record still says "running"
        // died without ignis-job.sh writing the ending — say so, because
        // otherwise it reads as a task that has been busy for hours.
        if (j.live === false) flags.push({ text: '· process gone' });
        if (j.perm === 'full') flags.push({ text: '· full permissions' });
        if (j.focus) flags.push({ text: '· focus', accent: true });
        // A task is Ignis's own dispatched job: it can be stopped (it has a
        // process group) and it can be made the default for vague references.
        // It is never "private" — that mark belongs to sessions the user
        // owns, not to work Ignis started himself.
        const jobActions = [];
        if (!j.focus) {
          jobActions.push({
            op: 'focus', text: 'focus',
            title: '"tell him to …" will mean this task',
          });
        }
        if (j.status === 'running' || j.status === 'starting') {
          jobActions.push({
            op: 'stop', text: 'stop', danger: true,
            title: 'terminate this task’s process group',
          });
        }
        box.appendChild(
          agentRow({
            status: j.status,
            name: jobTitle(j),
            opKind: 'job',
            opId: String(j.id),
            actions: jobActions,
            flags,
            meta:
              (j.name ? 'task ' + j.id + ' · ' : '') +
              j.agent +
              ' · ' +
              j.project +
              ' · ' +
              (STATUS_WORD[j.status] || j.status),
            sub: j.prompt || j.last_message,
            // An active task is interesting for how long it has been at it;
            // a finished one for how long ago it ended.
            since:
              j.status === 'running' || j.status === 'starting'
                ? j.started || j.updated
                : j.updated,
            address: jobAddress(j),
            title: j.last_message || j.prompt || '',
          })
        );
      });
    }

    if (sessions.length) {
      box.appendChild(groupLabel('sessions'));
      sessions.forEach((s) => {
        // `count` > 1 is an aggregate row: several sessions of the same kind
        // in the same project and the same state, folded together exactly as
        // the spoken status report folds them. The age and the last message
        // belong to the most recently active one.
        const n = s.count || 1;
        const key = s.kind + '|' + s.project + '|' + s.status;
        const open = !!S.agentExpanded[key];
        const members = s.members || [];

        // A folded row is a summary, and a row action on a summary is a lie:
        // "make this private" would mark exactly one of the four sessions it
        // claims to stand for. So a group offers expansion instead, and the
        // actions live on the individual rows underneath it.
        box.appendChild(
          agentRow({
            status: s.status,
            name: s.project + (n > 1 ? ' ×' + n : ''),
            flags: s.private ? [{ text: '· private' }] : [],
            meta: s.kind + ' · ' + (STATUS_WORD[s.status] || s.status),
            sub: s.last_message,
            since: s.updated,
            // Private sessions are shown but not addressable — see agentRow.
            address: s.private ? '' : sessionAddress(s),
            opKind: s.kind,
            opId: s.id,
            actions: n > 1 ? [] : sessionActions(s),
            title:
              (s.dir || '') +
              (s.private ? '\nprivate — Ignis leaves this session alone' : '') +
              (n > 1 ? '\n' + n + ' sessions — newest shown' : s.id ? '\n' + s.id : ''),
          })
        );

        if (n > 1 && members.length) {
          const more = document.createElement('div');
          more.className = 'agents-more is-link';
          more.textContent = open
            ? 'hide the ' + members.length + ' sessions'
            : 'show the ' + members.length +
              (members.length < n ? ' most recent' : '') + ' individually';
          more.addEventListener('click', () => {
            S.agentExpanded[key] = !open;
            renderAgents();
          });
          box.appendChild(more);
          if (open) {
            members.forEach((m) => {
              box.appendChild(
                agentRow({
                  status: s.status,
                  name: (m.id || '').slice(0, 8) || '?',
                  flags: [],
                  meta: s.kind + ' · ' + s.project + ' · ' +
                        (STATUS_WORD[s.status] || s.status),
                  since: m.updated,
                  address: '',
                  opKind: s.kind,
                  opId: m.id,
                  actions: sessionActions({ ...s, id: m.id }),
                  title: (s.dir || '') + (m.id ? '\n' + m.id : ''),
                })
              );
            });
          }
        }
      });
    }

    if (!jobs.length && !sessions.length) {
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
  }, AGE_TICK_MS);

  el.agentsRefresh.addEventListener('click', () => {
    if (!sendJSON({ t: 'agents' })) sys('warn', 'Not connected — cannot refresh.');
  });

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
  renderAgents();
  el.disconnect.disabled = true;

  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    setConn('closed', 'No microphone API');
    el.connect.disabled = true;
    sys('error', 'This browser exposes no getUserMedia — a secure context is required.');
  }

  sys('info', 'Ready. Click Connect to grant the microphone and open the session.');
})();

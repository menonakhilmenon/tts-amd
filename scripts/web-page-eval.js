/* web-page-eval.js — headless harness for web/app.js.
 *
 * `scripts/web-eval.py` drives a real server and asserts what comes back off
 * the socket. Nothing asserted what the PAGE puts on it, and after Phase 3b
 * that is where the interesting behaviour lives: every control is an op with
 * exact arguments, and the rules that keep a click safe (a folded row offers
 * nothing, a private row offers one thing, a redraw cannot retarget an armed
 * confirmation) are enforced in `app.js` and NOWHERE ELSE. The server cannot
 * check them — it has no idea which row was clicked.
 *
 * A browser in CI is not viable (docs/web-migration.md §8) and `web/` has no
 * build step and no dependencies, so this is the stand-in: a DOM shim thin
 * enough to read in one sitting, and `app.js` loaded into it unmodified. It
 * asserts on the JSON the page hands to `WebSocket.send`, which is exactly the
 * contract `docs/web-protocol.md` §3.4 specifies.
 *
 *     node scripts/web-page-eval.js
 *
 * Output is one machine-readable line per assertion, the same shape
 * web-eval.py emits so `validate-web.sh` can render both the same way:
 *
 *     RESULT <name> PASS|FAIL <detail>
 *
 * Exit status is 0 only if every assertion passed. No network, no server, no
 * state on disk: this reads app.js and nothing else. The op catalogue it
 * feeds the page is read from `ignis_ops.catalog("ui")` via python3, so a
 * control built from an enum or a range is asserted against the REAL registry
 * rather than a copy that would drift the same week.
 */
'use strict';

const fs = require('fs');
const path = require('path');
const { execFileSync } = require('child_process');

const REPO = path.resolve(__dirname, '..');
const APP = path.join(REPO, 'web', 'app.js');

/* ------------------------------------------------------------------ *
 * The DOM shim. Only what app.js actually touches.
 * ------------------------------------------------------------------ */

let anon = 0;

class El {
  constructor(tag) {
    this.tagName = (tag || 'div').toUpperCase();
    this.children = [];
    this.parent = null;
    this._text = '';
    this.attrs = {};
    this.listeners = {};
    this.style = { setProperty() {} };
    this.dataset = {};
    this._class = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.value = '';
    this.title = '';
    this.type = '';
    this.tabIndex = 0;
    this.id = 'anon' + (++anon);
    this.scrollHeight = 0;
    this.scrollTop = 0;
    this.clientHeight = 0;
    this.clientWidth = 100;
    this.classList = {
      add: (c) => { if (!this.cls().includes(c)) this.className = (this._class + ' ' + c).trim(); },
      remove: (c) => { this.className = this.cls().filter((x) => x !== c).join(' '); },
      contains: (c) => this.cls().includes(c),
      toggle: (c, on) => {
        const want = on === undefined ? !this.cls().includes(c) : on;
        if (want) this.classList.add(c); else this.classList.remove(c);
      },
    };
  }
  cls() { return this._class.split(/\s+/).filter(Boolean); }
  get className() { return this._class; }
  set className(v) { this._class = v || ''; }
  get childElementCount() { return this.children.length; }
  get firstElementChild() { return this.children[0]; }
  get textContent() {
    return this._text + this.children.map((c) => c.textContent).join('');
  }
  set textContent(v) { this._text = String(v); this.children = []; }
  appendChild(c) { c.parent = this; this.children.push(c); return c; }
  removeChild(c) { this.children = this.children.filter((x) => x !== c); }
  remove() { if (this.parent) this.parent.removeChild(this); }
  /* `class` is routed to className so an SVG node — which has no writable
     `className` in a real browser either, and is built with setAttribute for
     that reason — is still findable with withClass(). */
  setAttribute(k, v) {
    this.attrs[k] = v;
    if (k === 'class') this.className = v;
  }
  getAttribute(k) { return this.attrs[k]; }
  addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); }
  removeEventListener() {}
  dispatch(t) {
    (this.listeners[t] || []).forEach((fn) => fn({ preventDefault() {}, target: this }));
  }
  focus() { global.document.activeElement = this; }
  blur() {}
  setSelectionRange() {}
  getContext() { return { clearRect() {}, fillRect() {}, fillStyle: '' }; }

  /* -- assertion helpers -- */
  all(pred, out) {
    out = out || [];
    if (pred(this)) out.push(this);
    this.children.forEach((c) => c.all(pred, out));
    return out;
  }
  withClass(c) { return this.all((e) => e.cls().includes(c)); }
  options() { return this.all((e) => e.tagName === 'OPTION'); }
  /* Action buttons only: the row itself is a <button> too. */
  actions() {
    return this.all((e) => e.tagName === 'BUTTON' && !e.cls().includes('agent'))
      .map((b) => b);
  }
  labels() { return this.actions().map((b) => b.textContent); }
  press(label) {
    const b = this.actions().find((x) => x.textContent === label);
    if (!b) throw new Error('no button ' + JSON.stringify(label) + ' in [' + this.labels() + ']');
    b.dispatch('click');
  }
}

const byId = {};
/* The tag matters only where app.js reads a tag-specific property. */
const TAGS = {
  button: /^(connect|disconnect|cancel|ptt|agents-refresh|reminders-refresh|projects-refresh|vm-on|vm-off|target-clear|tab-log|tab-map)$/,
  form: /^(compose|dispatch-form|remind-form|target-form)$/,
  input: /^(text|autoscroll|openmic|d-instruction|d-elevated|r-mins|r-text|target-text|target-elev)$/,
  select: /^(device|d-agent|d-project)$/,
  canvas: /^meter$/,
};
function tagFor(id) {
  for (const t of Object.keys(TAGS)) if (TAGS[t].test(id)) return t;
  return 'div';
}

global.document = {
  activeElement: null,
  createElement: (t) => new El(t),
  /* The map is SVG (app.js §"agent map"). Same shim: the only difference in
     a browser is the namespace, and nothing here depends on it. */
  createElementNS: (ns, t) => new El(t),
  getElementById: (id) => byId[id] || (byId[id] = Object.assign(new El(tagFor(id)), { id })),
  addEventListener() {},
  hidden: false,
  body: Object.assign(new El('body'), { dataset: {} }),
};
global.window = { IGNIS_TOKEN: 'x'.repeat(32), addEventListener() {}, devicePixelRatio: 1 };
global.location = { protocol: 'http:', host: '127.0.0.1:8787' };
global.requestAnimationFrame = () => 0;
Object.defineProperty(global, 'navigator', {
  configurable: true,
  value: {
    mediaDevices: {
      getUserMedia: async () => ({
        getAudioTracks: () => [{ label: 'shim', getSettings: () => ({ deviceId: 'd0' }), addEventListener() {} }],
        getTracks: () => [{ stop() {} }],
      }),
      enumerateDevices: async () => [],
    },
  },
});

const sockets = [];
global.WebSocket = class {
  constructor(url) { this.url = url; this.readyState = 1; this.out = []; sockets.push(this); }
  send(x) { this.out.push(x); }
  close() { this.readyState = 3; if (this.onclose) this.onclose({ code: 1000, reason: '' }); }
};
global.WebSocket.OPEN = 1;

function FakeCtx(o) {
  return {
    state: 'running',
    sampleRate: o.sampleRate,
    destination: new El('dest'),
    audioWorklet: { addModule: async () => {} },
    resume: async () => {},
    close: () => Promise.resolve(),
    createMediaStreamSource: () => ({ connect() {}, disconnect() {} }),
  };
}
global.window.AudioContext = FakeCtx;
global.AudioWorkletNode = function () {
  return { port: { onmessage: null, postMessage() {} }, connect() {} };
};

/* ------------------------------------------------------------------ *
 * Assertions
 * ------------------------------------------------------------------ */

let failed = 0;
function res(name, ok, detail) {
  if (!ok) failed += 1;
  console.log('RESULT ' + name + ' ' + (ok ? 'PASS' : 'FAIL') + ' ' + (detail || ''));
}

/* ------------------------------------------------------------------ *
 * Drive it
 * ------------------------------------------------------------------ */

new Function(fs.readFileSync(APP, 'utf8'))();

const ws = () => sockets[sockets.length - 1];
const sent = () => ws().out.filter((x) => typeof x === 'string').map(JSON.parse);
const ops = () => sent().filter((m) => m.t === 'op');
const lastOp = () => ops()[ops().length - 1];
const say = (o) => ws().onmessage({ data: JSON.stringify(o) });
const reply = (rid, body) => say(Object.assign({ t: 'op-result', rid: rid }, body));
const board = () => byId['agents'];
const wraps = () => board().withClass('agent-wrap');

byId['connect'].dispatch('click');

setTimeout(main, 50);

function main() {
  if (!ws()) {
    res('page-connects', false, 'app.js opened no socket');
    process.exit(1);
  }
  res('page-connects', true, ws().url.split('?')[0]);
  ws().onopen();
  res('page-asks-for-the-catalogue',
      sent().some((m) => m.t === 'ops'),
      'the controls are built from {"t":"ops"}, not from a copy of the schema');

  /* The REAL registry, so an enum or a range asserted below is the one the
   * server would actually send. */
  const catalog = JSON.parse(execFileSync('python3', [
    '-c',
    'import sys, json; sys.path.insert(0, ' + JSON.stringify(path.join(REPO, 'scripts'))
      + '); import ignis_ops; print(json.dumps(ignis_ops.catalog("ui")))',
  ]).toString());
  say({ t: 'ops', catalog: catalog });

  res('page-panels-follow-the-catalogue',
      byId['dispatch-card'].hidden === false
      && byId['reminders-card'].hidden === false
      && byId['machine-card'].hidden === false,
      'dispatch, reminders and machine appear only once their ops are offered');

  res('page-loads-projects-and-reminders',
      ops().some((o) => o.op === 'projects.list')
      && ops().some((o) => o.op === 'reminder.list'),
      ops().map((o) => o.op).join(','));
  res('page-rids-every-op',
      ops().every((o) => typeof o.rid === 'string' && o.rid.length > 0),
      'a result has to be able to say which request it answers');

  const answer = (name, data) => {
    const req = ops().filter((o) => o.op === name).pop();
    reply(req.rid, { ok: true, op: name, data: data });
  };
  answer('projects.list', {
    projects: [{ name: 'tts-amd', dir: '/home/akhil/tts-amd' },
               { name: 'site', dir: '/home/akhil/site' }],
    count: 2,
  });
  answer('reminder.list', {
    reminders: [{ unit: 'ignis-remind-1', text: 'stretch',
                  due: Math.floor(Date.now() / 1000) + 600 }],
    count: 1,
  });

  res('page-project-picker-is-not-free-text',
      byId['d-project'].options().some((o) => o.value === '/home/akhil/site'),
      'job.dispatch takes a path, and the list comes from projects.list');
  res('page-agent-picker-from-the-enum',
      byId['d-agent'].options().map((o) => o.value).join(',') === 'claude,opencode',
      'the choices are job.dispatch.agent’s enum');
  res('page-reminder-range-from-the-schema',
      byId['r-mins'].min === '1' && byId['r-mins'].max === '1440',
      'minutes ' + byId['r-mins'].min + '..' + byId['r-mins'].max
        + ', from reminder.create.seconds');
  res('page-renders-projects-and-reminders',
      byId['projects'].textContent.includes('tts-amd')
      && byId['reminders'].textContent.includes('stretch'));

  /* ---- the board ------------------------------------------------ */
  const now = Math.floor(Date.now() / 1000);
  const snapshot = (jobName) => ({
    t: 'agents', ts: now,
    jobs: [{ id: 42, name: jobName, agent: 'claude', project: 'tts-amd',
             dir: '/tmp', status: 'running', live: true, perm: 'edits',
             prompt: 'p', started: now - 60, updated: now, focus: false }],
    sessions: [
      { id: 'sess-open', kind: 'claude', project: 'tts-amd', dir: '/tmp',
        status: 'idle', updated: now, count: 1, private: false, last_message: 'hi' },
      { id: 'sess-priv', kind: 'claude', project: 'secret', dir: '/tmp',
        status: 'idle', updated: now, count: 1, private: true, last_message: '' },
      { id: 'sess-fold', kind: 'opencode', project: 'many', dir: '/tmp',
        status: 'idle', updated: now, count: 3, private: false, last_message: 'x',
        members: [{ id: 'm1', updated: now }, { id: 'm2', updated: now }] },
    ],
    counts: {}, hidden: {}, invalid: 0,
  });
  say(snapshot('Locke'));

  const jobRow = () => wraps()[0];
  const openRow = () => wraps()[1];
  const privRow = () => wraps()[2];

  res('page-job-row-is-a-control',
      ['focus', 'stop', 'read', 'diff', 'send'].every((t) => jobRow().labels().includes(t))
      && !jobRow().labels().includes('private')
      && !jobRow().labels().includes('dismiss'),
      jobRow().labels().join(','));
  res('page-running-job-offers-no-undo',
      !jobRow().labels().includes('undo'),
      'job.undo refuses a running task; the row does not offer it either');

  jobRow().press('focus');
  res('page-row-carries-an-exact-id',
      lastOp().op === 'job.focus' && lastOp().args.job_id === 42
        && typeof lastOp().args.job_id === 'number',
      JSON.stringify(lastOp().args) + ' — an integer, not "tell Locke to "');

  jobRow().press('read');
  reply(lastOp().rid, { ok: true, op: 'job.read',
                        data: { job_id: 42, name: 'Locke',
                                message: 'I finished the thing.', updated: now } });
  res('page-renders-a-read', byId['log'].textContent.includes('I finished the thing.'));

  jobRow().press('diff');
  reply(lastOp().rid, { ok: true, op: 'job.diff',
                        data: { job_id: 42, name: 'Locke', dir: '/tmp',
                                files: ['a.py'], new: ['b.py'], added: 3,
                                removed: 1, commits: [], since: now } });
  res('page-renders-a-diff',
      byId['log'].textContent.includes('2 files')
      && byId['log'].textContent.includes('b.py'),
      '+3 / -1 over two files, from job.diff’s numbers');

  /* ---- gating ---------------------------------------------------- */
  jobRow().press('stop');
  const armReq = lastOp();
  res('page-gated-op-sends-no-token-first',
      armReq.op === 'job.stop' && !('confirm' in armReq),
      'the first click arms; nothing is redeemed');
  say({ t: 'op-result', rid: armReq.rid, ok: false, op: 'job.stop',
        error: { code: 'needs_confirm', message: 'job.stop needs a click' },
        confirm: { id: 'job.stop:abc123', ttl: 20, expires: now + 20,
                   summary: { job_id: 42 } } });
  res('page-row-asks-in-place',
      jobRow().withClass('agent-confirm').length === 1
      && jobRow().textContent.includes('Stop Locke?'),
      'the question is put on the row it belongs to');
  res('page-row-hides-its-actions-while-asking',
      jobRow().withClass('agent-actions').length === 0
      && jobRow().labels().join(',') === 'confirm,cancel',
      'while a row is asking, the answer is the only thing you can give it');

  /* THE ONE THAT MATTERS. The board redraws every four seconds. An armed
   * question must survive the redraw, and it must still name the row it was
   * armed for — a handler that looked its target back up in the current
   * snapshot could be pointed at a different task between render and click. */
  say(snapshot('Renamed'));
  res('page-armed-question-survives-a-redraw',
      jobRow().withClass('agent-confirm').length === 1,
      'the confirmation is keyed by (row, op), not by DOM position');
  jobRow().press('confirm');
  const redeem = lastOp();
  res('page-redeems-by-re-sending-the-op',
      redeem.op === 'job.stop' && redeem.confirm === 'job.stop:abc123'
      && redeem.args.job_id === 42,
      JSON.stringify(redeem));
  res('page-never-uses-confirm-redeem',
      !ops().some((o) => o.op === 'confirm.redeem'),
      'only the re-execute branch reaches an op body with `captured` (§5.4)');
  reply(redeem.rid, { ok: true, op: 'job.stop',
                      data: { job_id: 42, name: 'Locke', was: 'running', now: 'stopped' } });

  /* ---- sessions -------------------------------------------------- */
  res('page-session-row-is-a-control',
      ['private', 'read', 'send', 'dismiss'].every((t) => openRow().labels().includes(t)),
      openRow().labels().join(','));
  openRow().press('private');
  res('page-private-on-is-ungated',
      lastOp().op === 'session.private' && lastOp().args.on === true
      && lastOp().args.session.id === 'sess-open' && !('confirm' in lastOp()),
      'turning privacy ON only ever removes Ignis’s reach: first click');

  res('page-private-row-offers-only-its-own-privacy',
      privRow().labels().join(',') === 'un-private',
      'never read, never send: those are the acts the mark exists to prevent');
  const privBtn = privRow().withClass('agent')[0];
  res('page-private-row-is-inert',
      privBtn.tabIndex === -1 && privBtn.getAttribute('aria-disabled') === 'true'
      && privBtn.cls().includes('agent-inert'),
      'out of the tab order and announced as unavailable');

  const folded = board().all((e) => e.cls().includes('agent')
                                 && e.textContent.includes('×3'));
  res('page-folded-row-offers-no-actions',
      folded.length === 1 && (folded[0].parent === null
                              || folded[0].parent.className !== 'agent-wrap'),
      'a summary stands for several sessions and can name none of them');
  res('page-folded-row-is-inert',
      folded[0].tabIndex === -1 && folded[0].getAttribute('aria-disabled') === 'true',
      'expand it first; the members underneath carry the actions');

  /* ---- the send box ---------------------------------------------- */
  const composerBefore = byId['text'].value;
  openRow().press('send');
  res('page-send-selects-instead-of-prefilling',
      byId['target-form'].hidden === false && byId['text'].value === composerBefore,
      'the composer is untouched — no "tell the claude session in X to "');
  byId['target-text'].value = 'have another look at the logs';
  byId['target-form'].dispatch('submit');
  res('page-session-send-is-an-op',
      lastOp().op === 'session.send'
      && lastOp().args.session.kind === 'claude'
      && lastOp().args.session.id === 'sess-open'
      && lastOp().args.instruction === 'have another look at the logs',
      JSON.stringify(lastOp().args));

  /* ---- the hierarchy (protocol §3.1 job/session_id, §3.6) --------- */
  res('page-groups-rows-by-project',
      board().withClass('proj-head').some((h) => h.textContent.includes('tts-amd'))
      && board().withClass('proj-head').length === 3,
      'tts-amd, secret, many — a project header each, most wanting first');

  /* THE EDGE THAT WAS INVISIBLE. A dispatched task IS a session; before the
   * snapshot named the link, the two halves were a task row near the top and
   * an unrelated-looking session row further down. */
  const linked = {
    t: 'agents', ts: now,
    jobs: [{ id: 42, name: 'Locke', agent: 'claude', project: 'tts-amd',
             dir: '/tmp', status: 'running', live: true, perm: 'edits',
             session_id: 'sess-of-42', prompt: 'build the thing',
             started: now - 60, updated: now, focus: false }],
    sessions: [
      { id: 'sess-of-42', kind: 'claude', project: 'tts-amd', dir: '/tmp',
        status: 'running', updated: now, count: 1, private: false,
        job: { id: 42, name: 'Locke', status: 'running' }, last_message: 'working' },
      { id: 'sess-mine', kind: 'claude', project: 'tts-amd', dir: '/tmp',
        status: 'idle', updated: now, count: 1, private: false, job: null,
        last_message: 'hi' },
      { id: 'sess-fold', kind: 'opencode', project: 'many', dir: '/tmp',
        status: 'idle', updated: now, count: 3, private: false, job: null,
        last_message: 'x', members: [{ id: 'm1', updated: now },
                                     { id: 'm2', updated: now }] },
    ],
    counts: {}, hidden: {}, invalid: 0,
  };
  say(linked);

  const runsAs = board().withClass('is-runs-as');
  res('page-nests-a-task-session-under-its-task',
      runsAs.length === 1
      && runsAs[0].textContent.includes('runs as')
      && runsAs[0].textContent.includes('sess-of-'),
      'one process, one place on the board — not two rows that look unrelated');
  res('page-does-not-list-a-task-session-twice',
      board().withClass('agent').filter((r) => r.textContent.includes('sess-of-')).length === 1,
      'the session hangs under its task and nowhere else');

  /* ---- the map (§3.6) -------------------------------------------- */
  byId['tab-map'].dispatch('click');
  res('page-map-is-a-tab-not-an-overlay',
      byId['map'].hidden === false && byId['log'].hidden === true
      && byId['ptt'].hidden === false,
      'the talk bar stays reachable, so Esc keeps meaning “be quiet”');

  const canvas = () => byId['map-canvas'];
  const nodes = () => canvas().withClass('node');
  const nodeNamed = (s) => nodes().find((n) => n.textContent.includes(s));
  res('page-map-draws-the-whole-chain',
      !!nodeNamed('IGNIS') && !!nodeNamed('tts-amd') && !!nodeNamed('Locke')
      && !!nodeNamed('sess-of-'),
      'Ignis → project → task → the session it runs as');
  res('page-map-marks-the-runs-as-edge',
      canvas().withClass('is-runs').length === 1,
      'the one edge that says two rows are one process');

  nodeNamed('Locke').dispatch('click');
  res('page-map-node-carries-an-exact-id',
      byId['target-form'].hidden === false
      && byId['target-name'].textContent.includes('Locke'),
      'a node click selects by identity, exactly as a row click does');
  byId['map-detail'].press('focus');
  res('page-map-detail-actions-are-the-board-actions',
      lastOp().op === 'job.focus' && lastOp().args.job_id === 42,
      JSON.stringify(lastOp().args) + ' — the same descriptors, the same args');

  const groupNode = nodeNamed('×3');
  res('page-map-folds-a-group-like-the-board',
      !!groupNode && groupNode.textContent.includes('opencode'),
      'a summary node stands for three sessions and names none of them');
  groupNode.dispatch('click');
  res('page-map-expansion-is-the-boards-expansion',
      board().withClass('agent').some((r) => r.textContent.includes('m1'))
      && !!nodeNamed('m1'),
      'one state, two views — expand it anywhere and both agree');

  byId['tab-log'].dispatch('click');
  res('page-tabs-restore-the-transcript',
      byId['log'].hidden === false && byId['map'].hidden === true);

  /* ---- dispatch --------------------------------------------------- */
  byId['d-agent'].value = 'opencode';
  byId['d-project'].value = '/home/akhil/site';
  byId['d-instruction'].value = 'add a webinar page';
  byId['d-elevated'].checked = true;
  byId['dispatch-form'].dispatch('submit');
  const disp = lastOp();
  res('page-dispatch-carries-a-path',
      disp.op === 'job.dispatch' && disp.args.project_dir === '/home/akhil/site'
      && disp.args.agent === 'opencode' && disp.args.elevated === true,
      JSON.stringify(disp.args));
  say({ t: 'op-result', rid: disp.rid, ok: false, op: 'job.dispatch',
        error: { code: 'needs_confirm', message: 'needs a click' },
        confirm: { id: 'job.dispatch:zz', ttl: 120, expires: now + 120,
                   summary: { job_id: 7, name: 'Rydia', agent: 'opencode',
                              project: 'site', dir: '/home/akhil/site' } } });
  res('page-elevated-dispatch-arms-and-renders-its-confirmation',
      byId['dispatch-confirm'].textContent.includes('Rydia')
      && byId['dispatch-confirm'].textContent.includes('FULL permissions'),
      byId['dispatch-confirm'].textContent.slice(0, 70));
  byId['dispatch-confirm'].press('confirm');
  res('page-dispatch-redeem-is-byte-identical',
      lastOp().confirm === 'job.dispatch:zz'
      && JSON.stringify(lastOp().args) === JSON.stringify(disp.args),
      'the token is derived from the arguments, so only an identical re-send redeems');

  /* ---- confirmations armed elsewhere (§3.5) ------------------- */
  say({ t: 'pending', cards: [
    { id: 'job.undo:beef', op: 'job.undo', args: { job_id: 3 }, kind: 'undo',
      summary: { job_id: 3, name: 'Rydia', total: 7 },
      ttl: 120, expires: now + 120 } ] });
  res('page-renders-a-confirmation-armed-elsewhere',
      byId['pending'].withClass('pending-card').length === 1
      && byId['pending'].textContent.includes('7 files'),
      'a voice-armed undo has no control to ask from, so it gets a card');
  const card = byId['pending'].withClass('pending-card')[0];
  card.actions().find((b) => b.textContent === 'Confirm').disabled = false;
  card.press('Confirm');
  res('page-pending-card-redeems-by-re-sending-the-op',
      lastOp().op === 'job.undo' && lastOp().confirm === 'job.undo:beef'
      && lastOp().args.job_id === 3,
      JSON.stringify(lastOp()));
  say({ t: 'pending', cards: [] });
  res('page-pending-set-clears-the-card',
      byId['pending'].withClass('pending-card').length === 0,
      'the server sends the SET, so a redeemed card disappears with the record');
  res('page-never-sends-the-retired-confirm-message',
      !sent().some((m) => m.t === 'confirm'),
      '{"t":"confirm"} went with the pending.json singleton');

  /* ---- reminders, voicemode, and the one op that must NOT be wired -- */
  byId['r-mins'].value = '5';
  byId['r-text'].value = 'stand up';
  byId['remind-form'].dispatch('submit');
  res('page-reminder-create-sends-seconds',
      lastOp().op === 'reminder.create' && lastOp().args.seconds === 300
      && lastOp().args.text === 'stand up',
      JSON.stringify(lastOp().args));
  byId['r-mins'].value = '99999';
  byId['remind-form'].dispatch('submit');
  res('page-clamps-by-the-schema',
      lastOp().args.seconds === 86400,
      'reminder.create.seconds carries clamp:true, maximum 86400');
  byId['reminders'].press('cancel');
  res('page-reminder-cancel-uses-exact-units',
      lastOp().op === 'reminder.cancel'
      && JSON.stringify(lastOp().args.units) === '["ignis-remind-1"]',
      'matching "the stretch one" is bind(), and never crosses this boundary');

  byId['vm-off'].dispatch('click');
  res('page-voicemode-is-a-boolean',
      lastOp().op === 'voicemode.set' && lastOp().args.on === false,
      'not the free string do_voicemode used to take');

  byId['cancel'].dispatch('click');
  const tail = sent()[sent().length - 1];
  res('page-be-quiet-is-not-speech-cancel',
      tail.t === 'cancel' && !ops().some((o) => o.op === 'speech.cancel'),
      'speech.cancel runs hush.sh, the LOCAL path — it would silence nothing here');

  res('page-never-sends-the-agent-op-alias',
      !sent().some((m) => m.t === 'agent-op'),
      'the row actions are ops; the alias was deleted server-side in Phase 5, '
      + 'so sending one would now be an unknown message');

  process.exit(failed ? 1 : 0);
}

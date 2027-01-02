// Drive the shipped IIFE through its socket and toolbar, counting SDK requests.
const assert = require('node:assert/strict');
const { mock } = require('node:test');
mock.timers.enable({ apis: ['Date', 'setTimeout', 'setInterval'], now: 100000 });
const advance = ms => mock.timers.tick(ms);
global.document = new EventTarget();
function visibility(state) {
  document.visibilityState = state;
  document.dispatchEvent(new Event('visibilitychange'));
}
visibility('visible');
let socket, page, refresh;
global.WebSocket = class {
  constructor() { socket = this; }
  close() {}
};
function send(...kinds) {
  socket.onmessage({ data: JSON.stringify({ events: kinds.map(kind => ({ kind })) }) });
}

// Minimal SDK host: preserve state across the initial fetch and loaded render.
const state = [], effects = [], cleanup = [];
let slot = 0;
const hooks = {
  useState(initial) {
    const i = slot++;
    if (!(i in state)) state[i] = typeof initial === 'function' ? initial() : initial;
    return [state[i], value => { state[i] = typeof value === 'function' ? value(state[i]) : value; }];
  },
  useRef(initial) { return hooks.useState({ current: initial })[0]; },
  useMemo: fn => fn(),
  useCallback(fn, deps) {
    const i = slot++;
    if (!state[i] || deps.some((v, j) => v !== state[i].deps[j])) state[i] = { fn, deps };
    return state[i].fn;
  },
  useEffect(fn, deps) {
    const i = slot++;
    if (deps && state[i] && deps.every((v, j) => v === state[i][j])) return;
    state[i] = deps;
    effects.push(() => { cleanup[i]?.(); cleanup[i] = fn(); });
  },
};
const reads = { board: 0, caps: 0 };
global.location = new URL('http://localhost/kanban');
global.window = Object.assign(new EventTarget(), {
  location,
  __HERMES_PLUGINS__: { register(_name, component) { page = component; } },
  __HERMES_PLUGIN_SDK__: {
    components: {}, utils: { cn: () => '' }, hooks,
    React: { ...hooks, Component: class {}, createElement(type, props, ...children) {
      if (props?.onRefresh) refresh = props.onRefresh;
      return { type, children };
    } },
    buildWsUrl: async () => 'ws://localhost/events',
    async fetchJSON(url) {
      const endpoint = new URL(url, location).pathname.split('/').pop();
      if (endpoint in reads) reads[endpoint]++;
      return { columns: [], boards: [] };
    },
  },
});
require(require('node:path').resolve(process.argv[2]));

async function run() {
  for (let render = 0; render < 2; render++) {
    slot = 0;
    page().children.at(-1).type();
    effects.splice(0).forEach(effect => effect());
    await new Promise(resolve => setImmediate(resolve));
  }
  assert.deepEqual(reads, { board: 1, caps: 1 });
  send('heartbeat', 'heartbeat');
  advance(500);
  assert.equal(reads.board, 1);
  send('heartbeat', 'commented');
  advance(249);
  assert.equal(reads.board, 1);
  advance(1);
  assert.equal(reads.board, 2);

  for (let i = 0; i < 49; i++) { send('commented'); advance(200); }
  assert.equal(reads.board, 2, 'early live reload');
  refresh();
  assert.equal(reads.board, 3, 'manual refresh must bypass throttle');
  send('status_changed');
  advance(200);
  assert.equal(reads.board, 4, 'missing trailing reload');

  send('commented'); // already scheduled when the page hides
  visibility('hidden');
  for (let i = 0; i < 70; i++) { send('commented'); advance(1000); }
  assert.deepEqual(reads, { board: 4, caps: 1 }, 'background reads');
  visibility('visible');
  assert.deepEqual(reads, { board: 5, caps: 2 });
  visibility('hidden');
  send('heartbeat');
  visibility('visible');
  advance(10000);
  assert.deepEqual(reads, { board: 5, caps: 2 }, 'duplicate catch-up');
  send('commented');
  advance(250);
  assert.equal(reads.board, 6, 'slow reload after quiet');
  advance(19750);
  assert.equal(reads.caps, 3, 'caps polling did not resume');
  visibility('hidden'); // no visible timer pending for this batch
  send('commented');
  advance(1000);
  assert.equal(reads.board, 6);
  visibility('visible');
  assert.deepEqual(reads, { board: 7, caps: 3 }, 'hidden-only event missed');
  send('commented');
  visibility('hidden');
  advance(30000);
  cleanup.forEach(fn => fn?.());
  visibility('visible');
  advance(30000);
  assert.deepEqual(reads, { board: 7, caps: 3 }, 'reload after unmount');
  console.log('PASS');
}
run().finally(() => mock.timers.reset());

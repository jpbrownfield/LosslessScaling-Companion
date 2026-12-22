const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('companion/ui/dashboard.html', 'utf8');

function panel() {
  const nodes = {}, events = {}, requests = [];
  let tick = null, now = 0;
  function element(tag) {
    return {
      tag, children: [], attributes: {}, style: {setProperty() {}}, classList: {remove() {}, toggle() {}},
      appendChild(child) { this.children.push(child); },
      replaceChildren(fragment) { this.children = fragment?.children || []; },
      setAttribute(name, value) { this.attributes[name] = value; },
    };
  }
  const document = {
    hidden: false,
    addEventListener(name, fn) { events[name] = fn; },
    getElementById(id) { return nodes[id] ??= element('div'); },
    createElement: element, createDocumentFragment: () => element('fragment'),
    createElementNS: (_, tag) => element(tag),
  };
  const tab = document.getElementById('testingPanel');
  tab.hidden = true;
  const context = vm.createContext({
    document, window: document, WebSocket: {OPEN: 1},
    ws: {readyState: 1, send(message) { requests.push(JSON.parse(message)); }},
    setInterval(fn, ms) { assert.equal(ms, 2000); tick = fn; return 1; },
    clearInterval() { tick = null; }, performance: {now: () => now},
  });
  vm.runInContext(html.slice(html.indexOf('    const profilerHistory = [];'),
    html.indexOf('    let runtimeLogEntries = [];')), context);
  return {context, requests, events, nodes, tab, timer: () => tick,
    history: () => vm.runInContext('profilerHistory.length', context),
    sample(data) { now += 1000; context.receiveDebugProfile({status: 'Live', ...data}); }};
}

test('Debug only monitors while visible and resubscribes after reconnect', () => {
  const ui = panel();
  const {context, tab, events, requests} = ui;
  context.syncDebugProfiling();
  assert.equal(requests.length, 0);
  tab.hidden = false;
  context.syncDebugProfiling();
  context.syncDebugProfiling();
  assert.equal(requests.length, 1);
  ui.timer()();
  ui.sample({sourcePid: 1});
  assert.equal(ui.history(), 1);
  context.document.hidden = true;
  events.visibilitychange();
  ui.sample({sourcePid: 1});
  assert.equal(ui.history(), 0);
  assert.equal(ui.timer(), null);
  context.document.hidden = false;
  events.visibilitychange();
  context.ws.readyState = 3;
  context.syncDebugProfiling(false);
  context.ws = {...context.ws, readyState: 1};
  context.syncDebugProfiling();
  tab.hidden = true;
  context.syncDebugProfiling();
  assert.equal(ui.timer(), null);
  assert.deepEqual(requests.map(r => r.enabled), [true, true, false, true, true, false]);
  assert.ok(requests.every(r => r.type === 'SET_DEBUG_PROFILING'));
});

test('FPS and RTSS changes precede per-adapter graphs, with histories keyed by adapter', () => {
  const ui = panel();
  ui.tab.hidden = false;
  ui.context.syncDebugProfiling();
  const game = {sourcePid: 1, lsPid: 2, sourceName: 'Megabonk.exe', sourceFps: 90, scaledFps: 180,
    renderingGpu: 'RTX', outputDisplay: 'Panel', rtss: {mode: 'dynamic', method: 'async', limit: 90},
    gpus: [{id: 'one', name: 'RTX', game: 64, ls: 0}, {id: 'two', name: 'RTX', game: 1, ls: 45, rendering: true}]};
  ui.sample(game);
  ui.sample({...game, gpus: game.gpus.slice().reverse(), rtss: {...game.rtss, limit: 85}});
  const rows = ui.nodes.profilerRows.children;
  assert.equal(rows.length, 3);
  assert.equal(ui.nodes.profilerDisplay.textContent, 'Panel');
  assert.equal(ui.nodes.profilerSource.textContent, 'Megabonk.exe');
  assert.match(rows[0].children[0].children.at(-1).textContent, /Dynamic.*Async.*90.*85 FPS/);
  assert.match(rows[1].children[0].children[0].textContent, /Rendering/);
  const paths = rows.map(row => row.children[1].children[0].children.filter(n => n.tag === 'path'));
  assert.match(paths[0][2].attributes.d, /H600\.0V/);
  assert.equal(paths[1][1].attributes.d, 'M590.0 55.0L600.0 55.0');
  assert.equal(paths[2][0].attributes.d, 'M590.0 36.0L600.0 36.0');
  for (let i = 0; i < 64; ++i) ui.sample(game);
  assert.equal(ui.history(), 61);
  ui.sample({...game, sourcePid: 3});
  assert.equal(ui.history(), 1);
  ui.events.pagehide();
  assert.equal(ui.history(), 0);
  assert.equal(ui.timer(), null);
});

test('graphs break on missing measurements and delayed updates', () => {
  const {profilerPath} = panel().context;
  const path = profilerPath([[5, 0], [4, null], [3, 50], [0, 100]], 100, false);
  assert.equal(path, 'M550.0 100.0M570.0 50.0M600.0 0.0');
});

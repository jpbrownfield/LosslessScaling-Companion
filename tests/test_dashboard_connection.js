const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('companion/ui/dashboard.html', 'utf8');
const healthCode = html.slice(html.indexOf('    let wsHeartbeatTimer ='), html.indexOf('    let dashboardSessionToken ='));

test('benchmarks gate host tests separately and clear stale results on retry or failure', () => {
  const nodes = {};
  const document = {getElementById(id) {
    return nodes[id] ??= {dataset: {}, classList: {toggle() {}}};
  }};
  const context = vm.createContext({document, controlSettings: {}, renderHostComparison() {},
    renderRtssComparison() {}, renderDynamicLimiterBenchmark() {}});
  vm.runInContext(html.slice(html.indexOf('    function renderBenchmarkStatus(msg)'),
    html.indexOf('    function renderGpuCalibrationStatus(msg)')), context);
  const ready = {ready: true, tools: {workload: {ready: true}, presentmon: {ready: true}},
    result: {averageFps: 80}};
  context.renderBenchmarkStatus({...ready, hostAvailable: false});
  assert.equal(nodes.downloadPresentMonBtn.hidden, true);
  assert.equal(nodes.startPerformanceBenchmarkBtn.disabled, false);
  assert.equal(nodes.startHostComparisonBtn.disabled, true);
  assert.equal(nodes.startRtssComparisonBtn.disabled, true);
  assert.equal(nodes.hostBenchmarkHint.hidden, false);
  assert.equal(nodes.performanceBenchmarkResults.hidden, false);

  context.renderBenchmarkStatus({...ready, hostAvailable: true, running: true});
  assert.equal(nodes.performanceBenchmarkResults.hidden, true);
  assert.equal(nodes.startPerformanceBenchmarkBtn.disabled, true);
  assert.equal(nodes.benchmarkGpuTarget.disabled, true);

  context.renderBenchmarkStatus({...ready, hostAvailable: true, lastError: 'Missing workload'});
  assert.equal(nodes.performanceBenchmarkStatus.textContent, 'Missing workload');
  assert.equal(nodes.performanceBenchmarkResults.hidden, true);
  assert.equal(nodes.startHostComparisonBtn.disabled, false);
  assert.equal(nodes.benchmarkGpuTarget.disabled, false);
});

test('RTSS suggestions follow fixed multipliers and never overwrite the manual cap', () => {
  const nodes = {
    nativeOutputDisplay: {value: '2'}, rtssFramerateLimit: {value: '61'},
    nativeLsfgMultiplierRow: {hidden: false, querySelector: () => ({value: '3'})},
    nativeLsfg2MultiplierRow: {hidden: true, querySelector: () => ({value: 'X2'})},
    rtssTargetHelper: {}, rtssSuggestion: {}, applyRtssSuggestion: {dataset: {}},
  };
  const displays = [{lsDisplayId: 1, refreshHz: 165}, {lsDisplayId: 2, refreshHz: 240}];
  const context = vm.createContext({document: {getElementById: id => nodes[id]},
    controlSettings: {gpuInventory: {displays}}});
  vm.runInContext(html.slice(html.indexOf('    function updateRtssTargetHelper()'),
    html.indexOf('    function effectiveRtssMode()')), context);
  context.updateRtssTargetHelper();
  assert.equal(nodes.applyRtssSuggestion.dataset.limit, '80');
  assert.equal(nodes.rtssFramerateLimit.value, '61');
  nodes.nativeLsfgMultiplierRow.hidden = true;
  context.updateRtssTargetHelper();
  assert.equal(nodes.rtssSuggestion.hidden, true);
  nodes.nativeLsfg2MultiplierRow.hidden = false;
  nodes.nativeOutputDisplay.value = '0';
  context.updateRtssTargetHelper();
  assert.equal(nodes.rtssSuggestion.hidden, true);
  displays.pop();
  context.updateRtssTargetHelper();
  assert.equal(nodes.rtssSuggestion.hidden, false);
  assert.equal(nodes.applyRtssSuggestion.dataset.limit, '82');
});

test('live diagnostics and advanced settings stay on the Add-ons page outside the profile editor', () => {
  const host = html.slice(html.indexOf('<section class="addon-card addon-card-wide addon-host-card">'),
    html.indexOf('<section class="addon-package-section"'));
  assert.match(host, /Live diagnostics for the active profile/);
  assert.match(host, /id="addonManagerEnabled"[^>]*checked/);
  assert.match(host, /id="openProxyMenuBtn"/);
  assert.match(host, /id="addonRuntimeStatus"/);
  assert.doesNotMatch(html, /profileAddonRuntimeStatus/);
});

test('display settings omit routing diagnostics and clean install has a decorative recycle icon', () => {
  const display = html.slice(html.indexOf('<h2 class="settings-group-title">Display &amp; scaling'),
    html.indexOf('<h2 class="settings-group-title">App &amp; updates'));
  assert.doesNotMatch(html, /gpuRoutingStatus|gpuIndexRefreshStatus/);
  assert.match(display, /id="preferredScalingGpu"/);
  assert.match(display, /id="gpuCalibrationStatus"/);
  assert.match(html, /id="cleanInstallBtn"[^>]*><span aria-hidden="true">&#9851;<\/span>/);
});

function dashboard(settingsReady = true) {
  let now = 0;
  let tick;
  let cleared = 0;
  const nodes = new Map();
  const status = [];
  const sent = [];
  const socket = {readyState: 1, send: value => sent.push(JSON.parse(value)), close() { this.closed = true; }};
  const context = vm.createContext({
    ws: socket, WebSocket: {OPEN: 1}, Date: {now: () => now}, generalSettingsReady: settingsReady,
    document: {getElementById(id) { if (!nodes.has(id)) nodes.set(id, {attributes: {}, setAttribute(key, value) { this.attributes[key] = value; }}); return nodes.get(id); }},
    setInterval(fn) { tick = fn; return 1; }, clearInterval() { cleared++; },
    setRuntimeStatus: (...args) => status.push(args),
  });
  vm.runInContext(healthCode, context);
  return {context, nodes, status, socket, sent, cleared: () => cleared,
          advance(ms) { now += ms; tick(); }};
}

test('disconnect makes controls inert and explicitly marks displayed state as stale', () => {
  const app = dashboard();
  app.context.setCompanionConnected(false);
  assert.equal(app.nodes.get('dashboardContent').inert, true);
  assert.match(app.nodes.get('companionConnectionBanner').textContent, /disconnected.*stale/i);
  assert.deepEqual(app.status.at(-1), ['Companion disconnected', 'inactive']);
  app.context.setCompanionConnected(true);
  assert.equal(app.nodes.get('dashboardContent').inert, false);
  assert.equal(app.nodes.get('companionConnectionBanner').hidden, true);
});

test('an initial connection cannot expose defaults before saved settings are rendered', () => {
  const app = dashboard(false);
  app.context.setCompanionConnected(true);
  assert.equal(app.nodes.get('dashboardContent').inert, true);
  assert.equal(app.nodes.get('dashboardContent').attributes['aria-busy'], 'true');
  assert.equal(app.nodes.get('dashboardLoading').hidden, false);
  app.context.generalSettingsReady = true;
  app.context.updateDashboardReadiness();
  assert.equal(app.nodes.get('dashboardContent').inert, false);
  assert.equal(app.nodes.get('dashboardContent').attributes['aria-busy'], 'false');
  assert.equal(app.nodes.get('dashboardLoading').hidden, true);
});

test('settings arriving before runtime state do not enable disconnected controls', () => {
  const app = dashboard(false);
  app.context.generalSettingsReady = true;
  app.context.updateDashboardReadiness();
  assert.equal(app.nodes.get('dashboardContent').inert, true);
  app.context.setCompanionConnected(true);
  assert.equal(app.nodes.get('dashboardContent').inert, false);
});

test('the loading screen is present before scripts and released only after settings render', () => {
  assert.match(html, /id="dashboardContent" inert aria-busy="true"/);
  assert.match(html, /#dashboardContent\[aria-busy="true"\] \{ visibility: hidden; \}/);
  const settingsHandler = html.slice(html.indexOf("} else if (msg.type === 'GENERAL_SETTINGS'"), html.indexOf("} else if (msg.type === 'SCALE_NOW_SCHEDULED'"));
  assert.ok(settingsHandler.indexOf('renderControlSettings();') < settingsHandler.indexOf('generalSettingsReady = true;'));
  assert.ok(settingsHandler.indexOf('generalSettingsReady = true;') < settingsHandler.indexOf('updateDashboardReadiness();'));
});

test('saved settings are requested before slower graphics and addon probes', () => {
  const sent = [];
  const socket = {send: value => sent.push(JSON.parse(value).type)};
  const context = vm.createContext({socket, ws: socket, lastStateRevision: 0,
    startHeartbeat() {}, syncDebugProfiling() {}, publishEditorActivity() {}, addonEditorUnsaved: false});
  const onOpen = html.slice(html.indexOf('      ws.onopen = () => {'), html.indexOf('      ws.onmessage = (event) => {'));
  vm.runInContext(onOpen, context);
  socket.onopen();
  assert.equal(sent[0], 'GET_GENERAL_SETTINGS');
  assert.equal(sent.filter(type => type === 'GET_GENERAL_SETTINGS').length, 1);
  assert.ok(sent.includes('GET_GRAPHICS_STATUS'));
  assert.ok(sent.includes('GET_ADDON_RUNTIME_STATUS'));
});

test('a stalled backend disconnects after missed heartbeats', () => {
  const app = dashboard();
  app.context.startHeartbeat(app.socket);
  for (let i = 0; i < 7; i++) app.advance(1000);
  assert.equal(app.socket.closed, true);
  assert.equal(app.nodes.get('dashboardContent').inert, true);
  assert.match(app.nodes.get('companionConnectionBanner').textContent, /not responding/);
  assert.equal(app.sent[0].healthcheck, true);
});

test('resume from sleep allows a fresh health check before declaring a hang', () => {
  const app = dashboard();
  app.context.startHeartbeat(app.socket);
  app.advance(60000);
  assert.equal(app.socket.closed, undefined);
  assert.equal(app.sent.length, 1);
});

test('replaced sockets cannot send heartbeats and timers are cleaned up', () => {
  const app = dashboard();
  app.context.startHeartbeat(app.socket);
  app.context.ws = {readyState: 1};
  app.advance(1000);
  assert.equal(app.sent.length, 0);
  app.context.stopHeartbeat();
  assert.equal(app.cleared(), 1);
});

test('pending scaling commands are visible without claiming scaling is active', () => {
  const status = [];
  const context = vm.createContext({runtimeScalingActive: false, runtimeActiveProfile: null,
    renderProxyMenuAction() {}, renderRuntimeScalingStatus() {}, setRuntimeStatus: (...args) => status.push(args)});
  const runtimeCode = html.slice(html.indexOf('    function renderRuntime(msg)'), html.indexOf('    function activeProfileUsesProxy()'));
  vm.runInContext(runtimeCode, context);
  context.renderRuntime({isScalingActive: false, scalingControl: {state: 'pending', message: 'Waiting for scaling confirmation'}});
  assert.deepEqual(status.at(-1), ['Waiting for scaling confirmation', 'inactive']);
  assert.equal(context.runtimeScalingActive, false);
});

test('dynamic benchmark results render the target verdict and timestamped RTSS trace safely', () => {
  const nodes = new Map();
  const element = () => ({children: [], replaceChildren() {this.children = [];}, appendChild(child) {this.children.push(child);}});
  const context = vm.createContext({document: {
    getElementById(id) {if (!nodes.has(id)) nodes.set(id, element()); return nodes.get(id);},
    createElement: element,
  }});
  const code = html.slice(html.indexOf('    function renderDynamicLimiterBenchmark(result)'), html.indexOf('    function renderBenchmarkStatus(msg)'));
  vm.runInContext(code, context);
  context.renderDynamicLimiterBenchmark({dynamicLimiter: {status: 'pass', policy_version: 1, target_percent: 25, final_limit: 91, adjustment_count: 29,
    settling_headroom_percent: {median: 26}, settling_target_fraction: 0.95,
    simulation: {checks: {restart: 'pass'}}, load_cycle: {checks: {upward_recovery: 'inconclusive'}}},
    workloadResolution: {width: 3840, height: 2160},
    limiterTrace: [{elapsed_seconds: 31, current_limit: 91, rtss_readback_limit: 91, game_gpu_percent: 60, lossless_gpu_percent: 5, gpu_headroom_percent: 26, state: 'calibrated'}]});
  assert.match(nodes.get('dynamicLimiterBenchmarkSummary').textContent, /Reserve sustained: 25%.*3840 x 2160/);
  assert.match(nodes.get('dynamicLimiterBenchmarkSummary').textContent, /upward recovery — inconclusive.*restart — pass/);
  assert.equal(nodes.get('dynamicLimiterBenchmarkTrace').children.length, 1);
  assert.equal(nodes.get('dynamicLimiterBenchmarkTrace').children[0].children[2].textContent, 91);
  assert.equal(nodes.get('dynamicLimiterBenchmarkTrace').children[0].children[5].textContent, 26);
  context.renderDynamicLimiterBenchmark({dynamicLimiter: {status: 'pass', target_percent: 25}});
  assert.match(nodes.get('dynamicLimiterBenchmarkSummary').textContent, /retired LS utilization target/);
  context.renderDynamicLimiterBenchmark(null);
  assert.equal(nodes.get('dynamicLimiterBenchmarkResults').hidden, true);
  assert.equal(nodes.get('dynamicLimiterBenchmarkTrace').children.length, 0);
});

test('RTSS comparison presents measured metrics and explicit fallback coverage', () => {
  const nodes = new Map();
  const element = () => ({children: [], replaceChildren() {this.children = [];}, appendChild(child) {this.children.push(child);}});
  const context = vm.createContext({document: {
    getElementById(id) {if (!nodes.has(id)) nodes.set(id, element()); return nodes.get(id);},
    createElement: element,
  }});
  vm.runInContext(html.slice(html.indexOf('    function renderRtssComparison('),
    html.indexOf('    function renderBenchmarkStatus(msg)')), context);
  context.renderRtssComparison({status: 'pass', fallback_control: {status: 'skipped', reason: 'No control GPU'},
    rows: [{route: 'dual', api: 'WGC', method: 'nvidia_reflex', cap: 60, source_fps: 59.97,
      output_fps: 119.8, p95_ms: 8.7, p99_ms: 10.1, drops: 0, latency_ms: 17.4, fallback: 'unobserved', status: 'pass'}]});
  assert.match(nodes.get('rtssComparisonSummary').textContent, /60 FPS.*skipped.*No control GPU/);
  const row = nodes.get('rtssComparisonRows').children[0];
  assert.deepEqual(row.children.map(cell => cell.textContent),
    ['dual', 'WGC', 'Reflex', '59.97', '119.80', '8.70', '10.10', 0, '17.40', 'unobserved', 'pass']);
  context.renderRtssComparison(null);
  assert.equal(nodes.get('rtssComparisonResults').hidden, true);
});

test('live limiter progress is routed to the renderer and accumulates adjustment samples', () => {
  const rendered = [];
  const context = vm.createContext({renderDynamicLimiterBenchmark: result => rendered.push(result)});
  const code = html.slice(html.indexOf('    let dynamicBenchmarkTrace = [];'), html.indexOf('    function renderDynamicLimiterBenchmark(result)'));
  vm.runInContext(code, context);
  context.receiveDynamicLimiterProgress({sample: {current_limit: 120, lossless_gpu_percent: 10}, targetPercent: 25});
  context.receiveDynamicLimiterProgress({sample: {current_limit: 119, lossless_gpu_percent: 12}, targetPercent: 25});
  assert.equal(rendered.at(-1).dynamicLimiter.status, 'running');
  assert.equal(rendered.at(-1).dynamicLimiter.adjustment_count, 1);
  assert.equal(rendered.at(-1).limiterTrace.length, 2);
  assert.match(html, /msg.type === 'DYNAMIC_LIMITER_PROGRESS'\) \{\s*receiveDynamicLimiterProgress\(msg\);/);
  const started = html.slice(html.indexOf("} else if (msg.type === 'BENCHMARK_STARTED')"), html.indexOf("} else if (msg.type === 'GPU_CALIBRATION_STATUS')"));
  assert.match(started, /getElementById\('startDynamicLimiterBenchmarkBtn'\)\.disabled = true/);
});

test('host comparison separates source and scaled measurements and clears stale data', () => {
  const nodes = new Map();
  const element = () => ({children: [], replaceChildren() {this.children = [];}, appendChild(child) {this.children.push(child);}});
  const context = vm.createContext({document: {
    getElementById(id) {if (!nodes.has(id)) nodes.set(id, element()); return nodes.get(id);},
    createElement: element,
  }});
  vm.runInContext(html.slice(html.indexOf('    function renderHostComparison('),
    html.indexOf('    function renderBenchmarkStatus(msg)')), context);
  const sample = fps => ({fps, low: 53, variance_ms2: 0.34});
  context.renderHostComparison({status:'complete', stock:{source:sample(100), scaled:sample(200)},
    host:{source:sample(98), scaled:sample(196)}});
  const rows = nodes.get('hostComparisonRows');
  assert.equal(rows.children.length, 4);
  assert.deepEqual(rows.children[3].children.map(cell=>cell.textContent), ['Scaled','On','196.00','53.00','0.340']);
  assert.match(nodes.get('hostComparisonSummary').textContent, /Source -2.00%, Scaled -2.00%/);
  context.renderHostComparison({status:'inconclusive', reason:'Capture interrupted'});
  assert.equal(rows.children.length, 0);
  assert.equal(nodes.get('hostComparisonSummary').textContent, 'Capture interrupted');
});

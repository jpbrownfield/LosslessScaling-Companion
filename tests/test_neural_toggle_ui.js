const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('companion/ui/dashboard.html', 'utf8');
const start = html.indexOf('    function configureNeuralCapture()');
const end = html.indexOf('    function changeProfileScalingChoice', start);

test('LSFG 4 shares the LSFG 3 mode, fixed multiplier and adaptive target controls', () => {
  const selector = html.match(/<select id="nativeFrameGenerationType"[^>]*>(.*?)<\/select>/)[1];
  assert.match(selector, /<option value="LSFG4">LSFG 4<\/option>/);
  const fields = {};
  const nodes = {nativeFrameGenerationType: {value: 'LSFG4'}};
  for (const row of ['Mode', 'Multiplier', '2Multiplier', 'Target']) {
    const id = 'nativeLsfg' + row + 'Row';
    nodes[id] = {};
    fields['#' + id + ' [data-native-key]'] = {dataset: {nativeAvailable: 'true'}};
  }
  nodes.nativeLsfgMode = fields['#nativeLsfgModeRow [data-native-key]'];
  const context = {document: {getElementById: id => nodes[id], querySelector: sel => fields[sel]}};
  vm.runInNewContext(html.slice(html.indexOf('    function renderFrameGenerationModeSettings()'),
    html.indexOf('    function renderNativeGpuChoices()')), context);
  for (const type of ['LSFG4', 'LSFG3', 'LSFG2', 'LSFG1', 'OFF']) {
    nodes.nativeFrameGenerationType.value = type;
    const shared = ['LSFG3', 'LSFG4'].includes(type);
    for (const mode of ['FIXED', 'ADAPTIVE']) {
      nodes.nativeLsfgMode.value = mode;
      context.renderFrameGenerationModeSettings();
      assert.equal(nodes.nativeLsfgModeRow.hidden, !shared);
      assert.equal(nodes.nativeLsfgMultiplierRow.hidden, !shared || mode !== 'FIXED');
      assert.equal(nodes.nativeLsfgTargetRow.hidden, !shared || mode !== 'ADAPTIVE');
      assert.equal(nodes.nativeLsfg2MultiplierRow.hidden, type !== 'LSFG2');
    }
  }
});

test('NR configures WGC and saves capture and add-on changes together', () => {
  for (const [fg, scaling, expectedFg, expectedScaling] of [
    ['OFF', 'LS1', 'OFF', 'NIS'], ['OFF', 'Off', 'OFF', 'Off'],
    ['OFF', 'AddonDLSS', 'OFF', 'AddonDLSS'], ['OFF', 'AddonFSR', 'OFF', 'AddonFSR'],
    ['LSFG1', 'LS1', 'LSFG3', 'LS1'], ['LSFG2', 'NIS', 'LSFG3', 'NIS'],
    ['LSFG3', 'FSR', 'LSFG3', 'FSR'], ['LSFG4', 'Off', 'LSFG4', 'Off']
  ]) {
    const capture = {value: 'DXGI'}, generation = {value: fg}, scaler = {value: scaling};
    let saves = 0, renders = 0;
    const context = {document: {
      querySelector() { return capture; },
      getElementById(id) { return id === 'nativeFrameGenerationType' ? generation : scaler; }
    }, serializedScalingType(value) { return value.startsWith('Addon') ? 'NIS' : value; },
    profileUpscalerChanged() { saves++; }, renderFrameGenerationModeSettings() { renders++; }};
    vm.runInNewContext(html.slice(start, end), context);
    context.configureNeuralCapture();
    assert.equal(capture.value, 'WGC');
    assert.equal(generation.value, expectedFg);
    assert.equal(scaler.value, expectedScaling);
    assert.equal(saves, 1);
    assert.equal(renders, 1);
  }
});

const runtimeStart = html.indexOf('    function renderAddonRuntimeStatus(status)');
const runtimeEnd = html.indexOf('    function renderAddonEditor()', runtimeStart);
function runtimeStatus(status) {
  const output = {setAttribute(_, value) { this.state = value; }};
  const context = {document: {getElementById() { return output; }}};
  vm.runInNewContext(html.slice(runtimeStart, runtimeEnd), context);
  context.renderAddonRuntimeStatus({available: true, hostVersion: 'test', ...status});
  return output;
}

test('NR runtime marks native capture errors and missing backends as errors', () => {
  let output = runtimeStatus({neuralBackend: 'NVIDIA', addons: [
    {id: 'DLSSNR02', enabled: true, loaded: true, level: 2, status: 'Select WGC'}]});
  assert.equal(output.state, 'error');
  assert.match(output.textContent, /Select WGC/);
  output = runtimeStatus({neuralBackend: 'NVIDIA', addons: [
    {id: 'DLSSNR02', enabled: true, loaded: false}]});
  assert.equal(output.state, 'error');
  assert.match(output.textContent, /did not load/);
});

test('NR runtime distinguishes waiting and enabled settings from completed GPU work', () => {
  const waiting = runtimeStatus({neuralBackend: 'waiting'});
  assert.match(waiting.textContent, /Waiting for capture GPU/);
  assert.doesNotMatch(waiting.textContent, /disabled/);
  const active = {neuralBackend: 'NVIDIA', addons: [
    {id: 'DLSSNR02', enabled: true, loaded: true, level: 0, status: 'Ready'}]};
  assert.match(runtimeStatus(active).textContent, /No completed NR GPU stages/);
  assert.match(runtimeStatus({...active, metrics: {DLSSNR02: {model_ms: 5.3, flow_ms: 2}}}).textContent,
    /Last completed NR GPU stages: 7.30 ms/);
});
const assertRuntimeCapture = (capture) => runtimeStatus({neuralBackend: 'NVIDIA',
  addons: [{id: 'DLSSNR02', enabled: true, loaded: true, status: 'Waiting for a real capture'}], capture}).textContent;

test('capture status distinguishes missing settings, idle hooks and unmatched rendering', () => {
  assert.match(assertRuntimeCapture({configured: false, dispatches: 0, captures: 0}), /No applied LS capture settings/);
  assert.match(assertRuntimeCapture({configured: true, dispatches: 0, captures: 0, captureApi: 1,
    frameGeneration: 1, scaler: 3, runtimeVersion: '3.2.2.0'}), /No LS compute work observed/);
  const unmatched = assertRuntimeCapture({configured: true, dispatches: 150, captures: 0,
    captureApi: 1, frameGeneration: 1, scaler: 3, runtimeVersion: '3.2.2.0'});
  assert.match(unmatched, /0 frames \/ 150 compute dispatches/);
  assert.match(unmatched, /no supported capture matched/);
  assert.match(unmatched, /Applied capture: WGC; FG LSFG 3; Scaling NIS; LS 3.2.2.0/);
  const ls330 = {configured: true, runtimeVersion: '3.3.0.0', scaler: 0};
  assert.match(assertRuntimeCapture({...ls330, captureApi: 0, frameGeneration: 1}),
    /Applied capture: WGC; FG LSFG 4; Scaling Off; LS 3.3.0.0/);
  assert.match(assertRuntimeCapture({...ls330, captureApi: 1, frameGeneration: 2}),
    /Applied capture: DXGI; FG LSFG 3; Scaling Off; LS 3.3.0.0/);
  const ready = assertRuntimeCapture({configured: true, dispatches: 150, captures: 50,
    captureApi: 1, frameGeneration: 0, scaler: 3, runtimeVersion: '3.2.2.0'});
  assert.match(ready, /50 frames \/ 150 compute dispatches/);
  assert.doesNotMatch(ready, /no supported capture matched|No LS compute/);
});

test('runtime diagnostics stay outside profile editing and clear stale success on disconnect', () => {
  const nodes = Object.fromEntries(['addonRuntimeStatus'].map(id => [id, {
    setAttribute(_, value) { this.state = value; }, textContent: ''}]));
  const context = {document: {getElementById(id) { return nodes[id]; }}};
  vm.runInNewContext(html.slice(runtimeStart, runtimeEnd), context);
  context.renderAddonRuntimeStatus({available: true, hostVersion: 'test', neuralBackend: 'NVIDIA',
    addons: [{id: 'DLSSNR02', enabled: true, loaded: true, status: 'Waiting'}]});
  assert.match(nodes.addonRuntimeStatus.textContent, /NVIDIA/);
  context.renderAddonRuntimeStatus({available: false, reason: 'Lossless Scaling stopped'});
  for (const node of Object.values(nodes)) {
    assert.equal(node.state, 'unavailable');
    assert.equal(node.textContent, 'Lossless Scaling stopped');
  }
});

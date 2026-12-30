const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('companion/ui/dashboard.html', 'utf8');
const code = html.slice(html.indexOf('    function profileUpscalerChoice('), html.indexOf('    function syncNativeControlDisplay('));
const nativePayloadCode = html.slice(html.indexOf('    function nativeSettingsPayload()'), html.indexOf('    function setProfileEditorOpen('));

class Element {
  constructor(tag) { this.tag = tag; this.tagName = tag.toUpperCase(); this.children = []; this.events = {}; this.style = {}; this.value = ''; }
  append(...children) { this.children.push(...children.filter(child => typeof child !== "string")); }
  appendChild(child) { this.children.push(child); }
  replaceChildren() { this.children = []; }
  setAttribute(key, value) { this[key] = value; }
  getAttribute(key) { return this[key] ?? null; }
  addEventListener(name, callback) { this.events[name] = callback; }
  checkValidity() { return true; }
}

function editor() {
  const nodes = Object.fromEntries(['helpOverlayInstructions', 'addonScalingFields', 'nativeScalingSharpnessRow', 'addonEditorCards', 'addonShortcutHint', 'addonHostNotice', 'reshadeManagedProfile', 'profileId', 'addonEditorStatus', 'nativeScalingType', 'nativeFrameGenerationType', 'nativeCaptureApi', 'profileScalingTypeHint', 'nativePreferredGpu', 'nativeOutputDisplay'].map(id => [id, new Element('div')]));
  nodes.profileId.value = 'inactive-game-profile';
  nodes.nativeScalingType.value = 'NIS';
  nodes.nativeScalingType.options = ['NIS', 'FSR', 'AddonDLSS', 'AddonFSR', 'AddonXeSS'].map(value =>
    Object.assign(new Element('option'), {value, disabled: value.startsWith('Addon')}));
  nodes.nativeScalingType.dataset = {nativeKey: 'ScalingType', nativeAvailable: 'true'};
  nodes.nativeFrameGenerationType.value = 'OFF';
  nodes.nativeCaptureApi.value = 'DXGI';
  const sent = [];
  const profileSaves = [];
  const context = vm.createContext({
    notificationState: {repairSession: false},
    document: {getElementById: id => nodes[id], createElement: tag => new Element(tag),
      querySelector: selector => selector === '[data-native-key="CaptureApi"]' ? nodes.nativeCaptureApi : null,
      querySelectorAll: selector => {
        if (selector === '[data-native-key]') return [nodes.nativeScalingType];
        const attribute = /^\[([^\]]+)\]$/.exec(selector)?.[1];
        const matches = [];
        const walk = node => { if (attribute && node[attribute] != null) matches.push(node); node.children.forEach(walk); };
        Object.values(nodes).forEach(walk);
        return matches;
      }},
    addonEditorCatalog: [{id: 'DLSSNR02', name: 'DLSS 5', fields: [{key: 'scalePercent', label: 'Resolution', type: 'number', default: '50'}]},
      {id: 'DLSS4DLAA', name: 'DLSS Upscaler', fields: [
        {key: 'dlaaPreset', label: 'DLSS upscaling preset', type: 'select', options: [['12', 'L'], ['13', 'M']]},
        {key: 'companionSm86Mode', label: 'SM86 optimized Super Resolution', type: 'select',
          options: [['Off', 'Off'], ['L-INT8', 'L-INT8'], ['M-INT8', 'M-INT8']]}]},
      {id: 'FSR3UPSC', name: 'FSR Upscaler', fields: []}, {id: 'XESSUPSC', name: 'XeSS Upscaler', fields: []}],
    addonEditorDraft: {global: {custom: 17}, addons: {DLSSNR02: {enabled: true}, Future: {numeric: 2, text: 'keep', nested: {flag: true}}}},
    addonEditorTimer: null, addonEditorGeneration: 0, editingOriginalProfile: {},
    graphicsPackages: [{provider: 'ls-addon-manager'}],
    addonScalingSavePending: false, controlSettings: {addonManagerEnabled: true, hasNvidiaGpu: true},
    scheduleProfileAutosave: delay => profileSaves.push(delay),
    renderFrameGenerationModeSettings: () => {}, renderProxyMenuAction: () => {},
    setTimeout: () => 1, clearTimeout: () => {}, structuredClone,
    ws: {readyState: 1, send: data => sent.push(JSON.parse(data))}, WebSocket: {OPEN: 1},
  });
  context.addonEditorCatalog.forEach(addon => { addon.installed = true; });
  vm.runInContext(code, context);
  vm.runInContext(nativePayloadCode, context);
  context.renderAddonEditor();
  function find(label) {
    const walk = node => node['aria-label'] === label ? node : node.children.map(walk).find(Boolean);
    return walk(nodes.addonEditorCards) || walk(nodes.addonScalingFields);
  }
  function savedJson() {
    const values = [];
    const walk = node => {
      if (node.tag === 'pre') values.push(JSON.parse(node.textContent));
      node.children.forEach(walk);
    };
    walk(nodes.addonEditorCards);
    return values;
  }
  return {context, nodes, sent, find, savedJson, profileSaves};
}

test('inactive profile controls opt into DLSS and preserve unrelated JSON settings', () => {
  const {context, sent, find, profileSaves, nodes} = editor();
  assert.equal(context.addonEditorDraft.addons.DLSSNR02._enabled, false);
  const enabled = find('Enable DLSS 5');
  enabled.checked = true;
  enabled.events.change();
  context.saveAddonEditor();
  assert.equal(sent.length, 0, 'NR and capture settings must use the compound profile save');
  assert.equal(context.addonScalingSavePending, true);
  assert.ok(profileSaves.length > 0);
  assert.equal(nodes.nativeCaptureApi.value, 'WGC');
  const config = context.editingOriginalProfile.addon_config;
  assert.equal(config.addons.DLSSNR02._enabled, true);
  assert.equal(config.addons.Future.nested.flag, true);
  assert.equal(config.global.custom, 17);
  assert.equal(config.addons.DLSSNR02.scalePercent, undefined);
});

test('known numeric settings use upstream strings and unknown numeric values are preserved', () => {
  const {context, sent, find, savedJson} = editor();
  const resolution = find('Resolution');
  resolution.value = '60';
  resolution.events.change();
  assert.equal(find('numeric'), undefined, 'unknown values are compatibility data, not editable controls');
  assert.equal(context.addonEditorDraft.addons.Future.numeric, 2);
  context.saveAddonEditor();
  assert.equal(sent[0].config.addons.DLSSNR02.scalePercent, '60');
  assert.equal(sent[0].config.addons.Future.numeric, 2);
  assert.equal(sent[0].config.addons.Future.text, 'keep');
});

test('INT8 selection pins L/M, locks its standard preset and saves independently of NR', () => {
  const {context, find, sent} = editor();
  context.addonEditorDraft.addons.DLSSNR02.preset = '2';
  context.addonEditorDraft.addons.DLSS4DLAA = {_enabled: true};
  context.renderAddonEditor();
  for (const [mode, preset] of [['L-INT8', '12'], ['M-INT8', '13']]) {
    const backend = find('SM86 optimized Super Resolution');
    backend.value = mode;
    backend.events.change();
    const standard = find('DLSS upscaling preset');
    assert.equal(standard.value, preset);
    assert.equal(standard.disabled, true);
    context.saveAddonEditor();
    const saved = sent.at(-1).config.addons;
    assert.equal(saved.DLSS4DLAA.companionSm86Mode, mode);
    assert.equal(saved.DLSS4DLAA.dlaaPreset, preset);
    assert.equal(saved.DLSS4DLAA.scalerPerGame, '0');
    assert.equal(saved.DLSSNR02.preset, '2');
    assert.equal(saved.DLSSNR02.companionSm86Mode, undefined);
  }
  const backend = find('SM86 optimized Super Resolution');
  backend.value = 'Off';
  backend.events.change();
  const standard = find('DLSS upscaling preset');
  assert.equal(standard.disabled, false);
  standard.value = '';
  standard.events.change();
  context.saveAddonEditor();
  assert.equal(sent.at(-1).config.addons.DLSS4DLAA.dlaaPreset, undefined);
  assert.equal(sent.at(-1).config.addons.DLSS4DLAA.companionSm86Mode, 'Off');
});

test('the entire dashboard script parses', () => {
  new vm.Script(html.slice(html.indexOf('<script>') + 8, html.indexOf('</script>')));
});

test('DLSS scaling fields respect inventory and advanced backend controls stay in the panel', () => {
  const {context, nodes, find} = editor();
  context.addonEditorCatalog[0].fields.push({key: 'amdModelPath', label: 'AMD model', type: 'text'});
  context.addonEditorDraft.addons.DLSS4DLAA = {_enabled: true};
  context.renderAddonEditor();
  assert.equal(find('AMD model'), undefined);
  assert.equal(find('Enable DLSS Upscaler'), undefined);
  assert.equal(find('Enable FSR Upscaler'), undefined);
  assert.ok(find('Enable DLSS 5'));
  assert.ok(find('DLSS upscaling preset'));
  context.controlSettings.hasNvidiaGpu = false;
  assert.equal(context.addonVendorDetected('NVIDIA'), false);
  context.controlSettings.gpuInventory = {gpus: [{deviceId: 'PCI\\VEN_10DE'}]};
  assert.equal(context.addonVendorDetected('NVIDIA'), true);
});

test('hidden managed controls do not reappear as additional saved settings', () => {
  const {context, find} = editor();
  context.addonEditorCatalog[0].fields.push({key: 'apply', label: 'Comparison output', hidden: true});
  context.addonEditorDraft.addons.DLSSNR02.apply = '0';
  context.renderAddonEditor();
  assert.equal(find('Comparison output'), undefined);
  assert.equal(find('apply'), undefined);
  assert.ok(find('Resolution'));
});

test('host housekeeping fields stay hidden while unknown host settings survive', () => {
  const {context, find, savedJson} = editor();
  context.addonEditorDraft.global = {auto_load: false, ui: {open_on_start: true, customUi: 'keep'}};
  context.renderAddonEditor();
  assert.equal(find('auto load'), undefined);
  assert.equal(find('open on start'), undefined);
  assert.equal(find('custom Ui'), undefined);
  assert.equal(context.addonEditorDraft.global.ui.customUi, 'keep');
});

test('live scaling status immediately follows Scale Now inside the sidebar', () => {
  const footer = html.slice(html.indexOf('<div class="sidebar-footer">'), html.indexOf('<main id="mainContent"'));
  assert.ok(footer.indexOf('id="statusPill"') > footer.indexOf('id="scaleNowBtn"'));
  assert.equal((html.match(/id="statusPill"/g) || []).length, 1);
  assert.doesNotMatch(footer, /Switch to your app/);
});

test('advanced settings remain in Add-ons and the editor gives shortcut guidance', () => {
  assert.doesNotMatch(html, /disableOptionalAddonsBtn|Disable extra features/);
  assert.match(html, /id="openProxyMenuBtn"/);
  assert.match(html, /id="addonShortcutHint"/);
  assert.doesNotMatch(html, /openProfileAddonPanelBtn|addonEditorSearch|addonEditorSummary/);
});

test('addon toolbar binds and tolerates clicks before the connection opens', () => {
  const nodes = {};
  const context = vm.createContext({ws: null, WebSocket: {OPEN: 1},
    document: {getElementById: id => nodes[id] ||= {}}});
  vm.runInContext(html.slice(html.indexOf("    document.getElementById('refreshGraphicsBtn').onclick"),
    html.indexOf('    function downloadBenchmarkTool(')), context);
  nodes.refreshGraphicsBtn.onclick();
  nodes.openProxyMenuBtn.onclick();
  const sent = [];
  context.ws = {readyState: 1, send: message => sent.push(JSON.parse(message).type)};
  nodes.refreshGraphicsBtn.onclick();
  assert.deepEqual(sent, ['GET_GRAPHICS_STATUS', 'GET_ADDON_RUNTIME_STATUS', 'GET_ADDON_EDITOR_CATALOG']);
});

test('DLSS scaling selects native NIS, enables its add-on and disables competing upscalers only', () => {
  const {context, nodes, sent, profileSaves} = editor();
  const addons = context.addonEditorDraft.addons;
  addons.DLSS4DLAA = {_enabled: false, sharpen: '0.7', futureSetting: 'keep'};
  addons.FSR3UPSC = {_enabled: true, frameGen: '1'};
  addons.XESSUPSC = {_enabled: true};
  addons.VSRUPSC = {_enabled: true};
  addons.DLSSNR02._enabled = true;
  context.changeProfileScalingChoice('AddonDLSS');
  assert.equal(nodes.nativeScalingType.value, 'AddonDLSS');
  assert.equal(context.nativeSettingsPayload().ScalingType, 'NIS');
  assert.equal(addons.DLSS4DLAA._enabled, true);
  assert.equal(addons.DLSS4DLAA.futureSetting, 'keep');
  assert.equal(addons.DLSS4DLAA.sharpen, '0.7');
  for (const id of ['FSR3UPSC', 'XESSUPSC', 'VSRUPSC']) assert.equal(addons[id]._enabled, false);
  assert.equal(addons.FSR3UPSC.frameGen, '1');
  assert.equal(addons.DLSSNR02._enabled, true);
  assert.equal(addons.Future.nested.flag, true);
  assert.equal(context.addonScalingSavePending, true);
  context.saveAddonEditor();
  assert.equal(sent.length, 0, 'do not save the add-on config separately from native NIS');
  assert.ok(profileSaves.length > 0);
});

test('switching DLSS to addon FSR and then native FSR preserves a coherent native/add-on pair', () => {
  const {context, nodes} = editor();
  context.changeProfileScalingChoice('AddonDLSS');
  context.changeProfileScalingChoice('AddonFSR');
  assert.equal(nodes.nativeScalingType.value, 'AddonFSR');
  assert.equal(context.nativeSettingsPayload().ScalingType, 'NIS');
  assert.equal(context.addonEditorDraft.addons.DLSS4DLAA._enabled, false);
  assert.equal(context.addonEditorDraft.addons.FSR3UPSC._enabled, true);
  context.changeProfileScalingChoice('FSR');
  assert.equal(nodes.nativeScalingType.value, 'FSR');
  assert.equal(context.nativeSettingsPayload().ScalingType, 'FSR');
  assert.equal(context.addonEditorDraft.addons.FSR3UPSC._enabled, false);
});

test('reopening NIS profiles recognizes enabled addon modes but does not infer opt-in from legacy settings', () => {
  const {context} = editor();
  assert.equal(context.profileUpscalerChoice('NIS', {DLSS4DLAA: {_enabled: true}}), 'AddonDLSS');
  assert.equal(context.profileUpscalerChoice('NIS', {FSR3UPSC: {_enabled: true}}), 'AddonFSR');
  assert.equal(context.profileUpscalerChoice('NIS', {DLSS4DLAA: {enabled: true}}), 'NIS');
  assert.equal(context.profileUpscalerChoice('LS1', {DLSS4DLAA: {_enabled: true}}), 'LS1');
});

test('XeSS is selected through Scaling with no duplicate upscaler toggles', () => {
  const {context, nodes, find, sent} = editor();
  context.changeProfileScalingChoice('AddonXeSS');
  assert.equal(nodes.nativeScalingType.value, 'AddonXeSS');
  assert.equal(context.nativeSettingsPayload().ScalingType, 'NIS');
  assert.equal(context.addonEditorDraft.addons.XESSUPSC._enabled, true);
  assert.equal(find('Enable XeSS Upscaler'), undefined);
  assert.ok(find('Sharpening'));
  assert.equal(nodes.nativeScalingSharpnessRow.hidden, true);
  context.saveAddonEditor();
  assert.equal(sent.length, 0, 'scaling and enable flags save together');
  context.changeProfileScalingChoice('NIS');
  assert.equal(context.addonEditorDraft.addons.XESSUPSC._enabled, false);
  assert.equal(nodes.nativeScalingSharpnessRow.hidden, false);
});

test('manager upscalers require an installed and enabled host, native FSR stays available', () => {
  const {context, nodes} = editor();
  const disabled = () => nodes.nativeScalingType.options.filter(option => option.disabled).map(option => option.value);
  const managerModes = ['AddonDLSS', 'AddonFSR', 'AddonXeSS'];
  context.graphicsPackages = [{provider: 'reshade'}];
  context.updateProfileUpscalerAvailability();
  assert.deepEqual(disabled(), managerModes);
  assert.match(nodes.profileScalingTypeHint.textContent, /Install Companion Addon Host in Add-ons/);
  context.graphicsPackages.push({provider: 'ls-addon-manager'});
  context.controlSettings.addonManagerEnabled = false;
  context.updateProfileUpscalerAvailability();
  assert.deepEqual(disabled(), managerModes);
  assert.match(nodes.profileScalingTypeHint.textContent, /Add-ons.*Available to profiles/);
  context.controlSettings.addonManagerEnabled = true;
  context.updateProfileUpscalerAvailability();
  assert.deepEqual(disabled(), []);
  context.controlSettings.hasNvidiaGpu = false;
  context.updateProfileUpscalerAvailability();
  assert.deepEqual(disabled(), ['AddonDLSS']);
  assert.match(nodes.profileScalingTypeHint.textContent, /NVIDIA GPU/);
  context.addonEditorCatalog.find(addon => addon.id === 'FSR3UPSC').installed = false;
  context.updateProfileUpscalerAvailability();
  assert.deepEqual(disabled(), ['AddonDLSS', 'AddonFSR']);
  assert.match(nodes.profileScalingTypeHint.textContent, /Update Companion Addon Host.*FSR/);
  context.addonEditorCatalog = [];
  context.updateProfileUpscalerAvailability();
  assert.deepEqual(disabled(), managerModes);
});

test('unavailable saved upscalers keep their selection and tuning until the user switches', () => {
  const {context, nodes, profileSaves} = editor();
  context.addonEditorDraft.addons.XESSUPSC = {_enabled: true, sharpen: '0.4'};
  context.graphicsPackages = [];
  context.renderAddonEditor();
  assert.equal(nodes.nativeScalingType.value, 'AddonXeSS');
  assert.equal(nodes.addonScalingFields.disabled, true);
  assert.equal(context.nativeSettingsPayload().ScalingType, 'NIS');
  assert.equal(context.addonEditorDraft.addons.XESSUPSC._enabled, true);
  assert.equal(context.addonEditorDraft.addons.XESSUPSC.sharpen, '0.4');
  assert.equal(profileSaves.length, 0);
  context.graphicsPackages.push({provider: 'ls-addon-manager'});
  context.updateProfileUpscalerAvailability();
  assert.equal(nodes.addonScalingFields.disabled, false);
  context.controlSettings.addonManagerEnabled = false;
  context.updateProfileUpscalerAvailability();
  context.changeProfileScalingChoice('FSR');
  assert.equal(nodes.nativeScalingType.value, 'FSR');
  assert.equal(context.addonEditorDraft.addons.XESSUPSC._enabled, false);
});

test('only Neural Rendering is shown and hidden virtual display settings survive saves', () => {
  const {context, nodes, sent, find} = editor();
  context.addonEditorCatalog.push({id: 'WindowedMode', name: 'Virtual display', fields: []});
  context.addonEditorDraft.addons.WindowedMode = {_enabled: true, layout: 'custom'};
  context.renderAddonEditor();
  assert.ok(find('Enable DLSS 5'));
  assert.ok(find('Resolution'));
  assert.equal(find('Configure DLSS 5'), undefined);
  assert.equal(find('Enable Virtual display'), undefined);
  assert.ok(!nodes.addonEditorCards.children[1].hidden);
  assert.equal(context.addonEditorDraft.addons.DLSSNR02._enabled, false);
  const resolution = find('Resolution');
  resolution.value = '60';
  resolution.events.change();
  context.saveAddonEditor();
  assert.deepEqual(sent[0].config.addons.WindowedMode, {_enabled: true, layout: 'custom'});
});

test('Neural Rendering controls keep saving after a server response replaces the draft', () => {
  const {context, find, sent} = editor();
  const resolution = find('Resolution');
  const toggle = find('Enable DLSS 5');
  context.addonEditorDraft = structuredClone(context.addonEditorDraft);
  resolution.value = '65';
  resolution.events.change();
  context.saveAddonEditor();
  assert.equal(sent.at(-1).config.addons.DLSSNR02.scalePercent, '65');
  context.addonEditorDraft = structuredClone(context.addonEditorDraft);
  toggle.checked = true;
  toggle.events.change();
  assert.equal(context.addonEditorDraft.addons.DLSSNR02._enabled, true);
});

test('overlay instructions show saved bindings in order and handle cleared and disabled keys', () => {
  const {context, nodes} = editor();
  const hint = nodes.addonShortcutHint;
  const labels = () => hint.children.filter(child => child.tag === 'kbd').map(child => child.textContent);
  assert.deepEqual(labels(), ['Ctrl+Home', 'Insert']);
  context.controlSettings.overlayHotkeys = {overlay_toggle: 'shift+f6', addon_manager: 'alt+pageup'};
  context.renderAddonShortcutHint();
  assert.deepEqual(labels(), ['Shift+F6', 'Alt+Page Up']);
  context.controlSettings.overlayHotkeys.addon_manager = '';
  context.renderAddonShortcutHint();
  assert.deepEqual(labels(), []);
  assert.match(hint.textContent, /set an Advanced add-on panel shortcut/);
  context.controlSettings.overlayHotkeys = {overlay_toggle: ''};
  context.renderAddonShortcutHint();
  assert.match(hint.textContent, /set a Companion overlay shortcut/);
  context.controlSettings.overlayIndicatorEnabled = false;
  context.renderAddonShortcutHint();
  assert.match(hint.textContent, /enable Show Overlay/);
  context.controlSettings.addonManagerEnabled = false;
  context.renderAddonShortcutHint();
  assert.match(hint.textContent, /Turn on the add-on host/);
});

test('basic controls retain advanced and unknown values without exposing them', () => {
  const {context, find, sent} = editor();
  context.addonEditorCatalog[0].fields.push({key: 'flowQuality', label: 'Optical flow quality', type: 'number'});
  context.addonEditorDraft.addons.DLSSNR02.flowQuality = '3';
  context.addonEditorDraft.addons.DLSSNR02.futureValue = 7;
  context.renderAddonEditor();
  assert.equal(find('Optical flow quality'), undefined);
  assert.equal(find('future Value'), undefined);
  const resolution = find('Resolution');
  resolution.value = '75';
  resolution.events.change();
  context.saveAddonEditor();
  const saved = sent.at(-1).config.addons;
  assert.equal(saved.DLSSNR02.flowQuality, '3');
  assert.equal(saved.DLSSNR02.futureValue, 7);
  assert.equal(saved.Future.nested.flag, true);
});

test('sharpening follows the selected scaler and migrates legacy strength only on edit', () => {
  const {context, nodes, find} = editor();
  context.addonEditorDraft.addons.DLSS4DLAA = {_enabled: true, sharpen: '0.8'};
  context.renderAddonEditor();
  assert.equal(find('Sharpening').value, '0.5');
  assert.equal(context.addonEditorDraft.addons.DLSS4DLAA.sharpen, '0.8');
  const sharpness = find('Sharpening');
  sharpness.value = '0.7';
  sharpness.events.change();
  assert.equal(context.addonEditorDraft.addons.DLSS4DLAA.sharpen, '0.7');
  assert.equal(context.addonEditorDraft.addons.DLSS4DLAA.sharpenScale, '1.6');
  assert.equal(context.addonEditorDraft.addons.DLSS4DLAA.scalerPerGame, '0');
  context.changeProfileScalingChoice('AddonFSR');
  assert.equal(find('DLSS upscaling preset'), undefined);
  assert.equal(find('Sharpening').value, '');
  assert.equal(nodes.nativeScalingSharpnessRow.hidden, true);
});

test('included shader presets have edit controls and imported presets have named delete controls', () => {
  const list = {innerHTML: ''};
  const context = vm.createContext({
    document: {getElementById: () => list},
    escapeHtml: text => String(text).replaceAll('&', '&amp;').replaceAll('"', '&quot;'),
    reshadeProfiles: [{id: 'included', name: 'Built in', builtin: true, shaders: {pack: ['one.fx']}},
      {id: 'custom', name: 'My preset', imported_preset: true}],
  });
  vm.runInContext(html.slice(html.indexOf('    function renderReshadeProfileList()'),
    html.indexOf('    function updateShaderPackSelectionState(')), context);
  context.renderReshadeProfileList();
  assert.match(list.innerHTML, /Included preset/);
  assert.doesNotMatch(list.innerHTML, /deleteReshadeProfile\('included'\)/);
  assert.match(list.innerHTML, /aria-label="Edit Built in"/);
  assert.match(list.innerHTML, /aria-label="Delete My preset"/);
  assert.match(list.innerHTML, /Imported preset/);
});

test('an unavailable processor cannot be newly enabled and host-disabled profiles remain editable', () => {
  const {context, nodes, find} = editor();
  context.addonEditorCatalog[0].installed = false;
  context.controlSettings.addonManagerEnabled = false;
  context.renderAddonEditor();
  assert.equal(find('Enable DLSS 5').disabled, true);
  assert.equal(nodes.addonHostNotice.hidden, false);
  assert.ok(find('Resolution'));
  context.addonEditorDraft.addons.DLSSNR02._enabled = true;
  context.renderAddonEditor();
  assert.equal(find('Enable DLSS 5').disabled, false, 'a missing processor can still be turned off');
});

test('GPU saves use the identity of the displayed option even after inventory reordering', () => {
  const {context, nodes} = editor();
  nodes.nativePreferredGpu.value = '1';
  nodes.nativePreferredGpu.selectedOptions = [{dataset: {deviceId: 'nvidia-old', deviceName: 'NVIDIA RTX'}}];
  nodes.nativeOutputDisplay.value = '2';
  nodes.nativeOutputDisplay.selectedOptions = [{dataset: {deviceId: 'monitor-id', deviceName: 'Gaming monitor'}}];
  context.controlSettings.gpuInventory = {gpus: [{lsGpuId: 1, deviceId: 'amd', name: 'AMD'}]};
  const payload = context.profileGpuSelectionPayload();
  assert.equal(payload.preferred_gpu_device_id, 'nvidia-old');
  assert.equal(payload.preferred_gpu_name, 'NVIDIA RTX');
  assert.equal(payload.output_display_device_id, 'monitor-id');
  nodes.nativePreferredGpu.value = '0';
  assert.equal(context.profileGpuSelectionPayload().preferred_gpu_device_id, null);
});

test('automatic AMD backend stays internal and runtime status uses its inference metrics', () => {
  const {context, nodes} = editor();
  context.addonEditorDraft.addons['LSC-AMDNR'] = {_enabled: true, dataPath: 'cache'};
  context.renderAddonEditor();
  const labels = [];
  const walk = node => { if (node['aria-label']) labels.push(node['aria-label']); node.children.forEach(walk); };
  walk(nodes.addonEditorCards);
  assert.equal(labels.some(label => label.includes('LSC-AMDNR')), false);
  nodes.addonRuntimeStatus = new Element('div');
  context.renderAddonRuntimeStatus({available: true, hostVersion: 'build-5-lsc.3', neuralBackend: 'AMD',
    addons: [{id: 'DLSSNR02', enabled: true, status: 'NVIDIA waiting'}, {id: 'LSC-AMDNR', enabled: true, status: 'AMD NR active'}],
    metrics: {'LSC-AMDNR': {results: 2, inference_fps: 24.5, result_age: 3, flow_ms: 1.25}}});
  assert.match(nodes.addonRuntimeStatus.textContent, /AMD NR active/);
  assert.match(nodes.addonRuntimeStatus.textContent, /24.5 NR evaluations\/s/);
  assert.doesNotMatch(nodes.addonRuntimeStatus.textContent, /NVIDIA waiting/);
  context.renderAddonRuntimeStatus({available: true, hostVersion: 'build-5-lsc.3', neuralBackend: 'AMD', addons: [], metrics: {}});
  assert.match(nodes.addonRuntimeStatus.textContent, /No inference result confirmed/);
});

test('overlay NR toggles update the visible profile and preserve unsaved edits', () => {
  const {context, find, nodes} = editor();
  const id = nodes.profileId.value;
  context.editingOriginalProfile = {id, name: 'Game'};
  context.addonEditorUnsaved = context.profileSaveInFlight = false;
  const profile = {id, addon_config: {global: {}, addons: {DLSSNR02: {_enabled: true}}},
    graphics: {neural_render: {implementation: 'lsp_neural_render'}}};
  context.refreshOverlayEditor(profile);
  assert.equal(find('Enable DLSS 5').checked, true);
  const off = {id, addon_config: {global: {}, addons: {DLSSNR02: {_enabled: false}}},
    graphics: {neural_render: {implementation: 'disabled'}}};
  context.refreshOverlayEditor({...off, id: 'other'});
  assert.equal(find('Enable DLSS 5').checked, true);
  context.addonEditorUnsaved = true;
  context.refreshOverlayEditor(off);
  assert.equal(find('Enable DLSS 5').checked, true);
  context.addonEditorUnsaved = false;
  context.refreshOverlayEditor(off);
  assert.equal(find('Enable DLSS 5').checked, false);
  assert.equal(context.editingOriginalProfile.addonBaseline.addons.DLSSNR02._enabled, false);
  assert.equal(context.editingOriginalProfile.graphics.neural_render.implementation, 'disabled');
  assert.equal(context.editingOriginalProfile.name, 'Game');
});

test('Help reflects custom overlay bindings and explains missing shortcuts', () => {
  const {context, nodes} = editor();
  const hint = nodes.helpOverlayInstructions;
  hint.replaceChildren = (...items) => { hint.children = items; };
  hint.append = (...items) => hint.children.push(...items);
  context.controlSettings.overlayHotkeys = {overlay_toggle: 'alt+f8', addon_manager: 'shift+insert'};
  context.controlSettings.reshadeOverlayHotkey = 'ctrl+pageup';
  context.renderHelpOverlayInstructions();
  const keys = () => hint.children.filter(item => item.tag === 'kbd').map(item => item.textContent);
  assert.deepEqual(keys(), ['Alt+F8', 'Shift+Insert', 'Ctrl+Page Up']);
  context.controlSettings.overlayHotkeys.addon_manager = '';
  context.renderHelpOverlayInstructions();
  assert.deepEqual(keys(), ['Alt+F8', 'Ctrl+Page Up']);
  assert.match(hint.children.join(''), /Set an Advanced add-on panel shortcut/);
  context.controlSettings.overlayIndicatorEnabled = false;
  context.renderHelpOverlayInstructions();
  assert.match(hint.textContent, /turn on Show Overlay/);
});

test('profile host switch preserves saved effects and exposes native NIS', () => {
  const {nodes, context} = editor();
  for (const id of ['profileAddonManagerEnabled','profileAddonManagerHelp','profileReshadeFields','specialKSettings']) {
    nodes[id] = new Element('div');
  }
  context.graphicsPackages = [{provider:'ls-addon-manager'}];
  context.controlSettings.addonManagerEnabled = true;
  context.addonEditorDraft.addons.FSR3UPSC = {_enabled:true};
  nodes.nativeScalingType.value = 'AddonFSR';
  nodes.profileAddonManagerEnabled.checked = false;
  context.renderProfileScalingChoice();
  assert.equal(nodes.nativeScalingType.value, 'NIS');
  for (const id of ['profileReshadeFields', 'specialKSettings', 'addonEditorCards']) assert.equal(nodes[id].disabled, true);
  nodes.profileAddonManagerEnabled.checked = true;
  context.renderProfileScalingChoice();
  assert.equal(nodes.nativeScalingType.value, 'AddonFSR');
  assert.equal(nodes.profileReshadeFields.disabled, false);
});

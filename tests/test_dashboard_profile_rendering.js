const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('companion/ui/dashboard.html', 'utf8');
const code = html.slice(html.indexOf('    function renderProfiles()'),
  html.indexOf('    function renderReshadeProfileChoices('));

test('process search preserves the profile count and the empty profile action opens Add', () => {
  let clicks = 0;
  const button = {};
  const nodes = {
    profileList: {dataset: {}, querySelector: () => button}, profileSearch: {value: 'game'},
    profileCount: {}, procSearch: {value: 'game'}, processList: {},
    addProfileBtn: {click() { clicks++; }}
  };
  const context = vm.createContext({
    document: {getElementById: id => nodes[id]}, profiles: [],
    runningProcesses: [{name: 'game.exe', pid: 1}], dashboardSessionToken: 'session',
    profileTargets: () => '', escapeHtml: value => value,
  });
  vm.runInContext(html.slice(html.indexOf('    function renderProcesses()'),
    html.indexOf('    function profileAvatar(')) + code, context);
  context.renderProfiles();
  button.onclick();
  assert.equal(clicks, 1);
  context.renderProcesses();
  assert.equal(nodes.profileCount.textContent, '0 matching profiles');
  assert.match(nodes.processList.innerHTML, /game\.exe/);
  context.profiles = [{name: 'Editor'}];
  context.renderProfiles();
  assert.match(nodes.profileList.innerHTML, /No matching profiles/);
  assert.doesNotMatch(nodes.profileList.innerHTML, /Add your first profile/);
});

test('unchanged config pushes preserve profile buttons and loaded icons', () => {
  let replacements = 0;
  const list = {dataset: {}, set innerHTML(value) { replacements++; this.markup = value; }};
  const nodes = {profileList: list, profileSearch: {value: ''}, profileCount: {textContent: ''}};
  const context = vm.createContext({
    document: {getElementById: id => nodes[id]},
    profiles: [{id: 'game', name: 'Game', target_process: 'game.exe', iconVersion: '1'}],
    dashboardSessionToken: 'session',
    profileTargets: p => p.target_process || '', profileHasTarget: () => true,
    profileAvatar: () => '<img>', escapeHtml: value => value,
  });
  vm.runInContext(code, context);
  context.renderProfiles();
  for (let i = 0; i < 10; i++) {
    context.profiles = JSON.parse(JSON.stringify(context.profiles));
    context.renderProfiles();
  }
  assert.equal(replacements, 1);
  context.profiles[0].name = 'Renamed';
  context.renderProfiles();
  assert.equal(replacements, 2);
  assert.match(list.markup, /Renamed/);
  context.profiles[0].iconVersion = '2';
  context.renderProfiles();
  assert.equal(replacements, 3);
  nodes.profileSearch.value = 'no match';
  context.renderProfiles();
  assert.match(list.markup, /No matching profiles/);
  context.dashboardSessionToken = 'new-session';
  context.renderProfiles();
  assert.equal(replacements, 5);
});
